"""Unit tests for ``mini_ork.verify.recheck`` (VF-K12b).

Hermetic: throwaway git repos under ``tmp_path``, the real ``git`` binary, no
docker (the image tier is exercised through the digest refusal and a stubbed
``subprocess.run``), no model, no network.
"""
from __future__ import annotations

import ast
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import mini_ork.verify.recheck as rk  # noqa: E402

MODULE_PATH = Path(rk.__file__).resolve()

PY = shlex.quote(sys.executable)
PASS_CMD = f"{PY} -c 'import calc; assert calc.add(2, 3) == 5'"
FAIL_CMD = f"{PY} -c 'import calc; assert calc.add(2, 3) == 6'"
FIX_BODY = "def add(a, b):\n    return a + b\n"
MUL_BODY = "def add(a, b):\n    return a * b\n"
GIT = ["git", "-c", "user.email=unit@example.com", "-c", "user.name=Unit Test"]
GOOD_DIGEST = "example/repo@sha256:" + "ab" * 32
REPORT_KEYS = {
    "schema", "status", "reason", "run_dir", "base", "patch", "tier", "image",
    "original", "commands", "checked_at",
}


def _git(cwd, *args, check=True):
    return subprocess.run(
        GIT + list(args), cwd=str(cwd), capture_output=True, text=True,
        check=check,
    )


def build_repo(tmp):
    repo = Path(tmp) / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def make_patch(repo, new_body):
    """A ``git diff`` patch turning calc.py into ``new_body``; repo restored."""
    (repo / "calc.py").write_text(new_body)
    patch = _git(repo, "diff").stdout
    _git(repo, "checkout", "--", ".")
    assert "diff --git" in patch
    return patch


def base_of(repo):
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def build_run_dir(tmp, sha, patch_text, original, commands=(PASS_CMD,),
                  patch_name="framework-edit.diff"):
    rd = Path(tmp) / "run"
    rd.mkdir(parents=True)
    (rd / "run_profile.json").write_text(
        json.dumps({"verification_command": list(commands)})
    )
    (rd / "pre-implementer-ref").write_text(sha + "\n")
    (rd / patch_name).write_text(patch_text)
    (rd / "verifier_test.json").write_text(json.dumps(original))
    return rd


def worktree_entries(repo):
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    return [line for line in out.splitlines() if line.startswith("worktree ")]


def run_cli(args, cwd):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.recheck"] + [str(a) for a in args],
        cwd=str(cwd), capture_output=True, text=True, env=env, timeout=180,
    )


# ---------------------------------------------------------------- module


def test_constants_and_preamble_are_stdlib_only():
    assert rk.SCHEMA == "mini-ork.recheck/v1"
    assert (rk.REPRODUCED, rk.DIVERGED, rk.UNVERIFIED) == (
        "REPRODUCED", "DIVERGED", "UNVERIFIED",
    )
    assert tuple(rk.PATCH_FILES) == (
        "framework-edit.diff", "candidate.diff", "review-diff.patch",
    )
    assert rk.DEFAULT_TIMEOUT_S == 900.0
    assert issubclass(rk.RecheckError, Exception)

    tree = ast.parse(MODULE_PATH.read_text())
    first = tree.body[0]
    assert isinstance(first, ast.ImportFrom)
    assert first.module == "__future__"
    assert [a.name for a in first.names] == ["annotations"]

    # ``sys.stdlib_module_names`` exists from Python 3.10; skip the full scan
    # on older interpreters where the set is unavailable.
    stdlib_names = getattr(sys, "stdlib_module_names", None)
    if stdlib_names is not None:
        allowed = set(stdlib_names) | {"__future__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in allowed, alias.name
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    assert node.module.split(".")[0] in allowed, node.module


# ---------------------------------------------------------------- reconstruct


def test_reconstruct_builds_detached_patched_worktree(tmp_path):
    repo = build_repo(tmp_path)
    sha = base_of(repo)
    patch_file = tmp_path / "p.diff"
    patch_file.write_text(make_patch(repo, FIX_BODY))
    dest = tmp_path / "wt"
    dest.mkdir()

    rk.reconstruct(str(repo), sha, str(patch_file), str(dest))

    assert (dest / "calc.py").read_text() == FIX_BODY
    head = subprocess.run(
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        capture_output=True, text=True,
    )
    assert head.stdout.strip() == sha
    sym = subprocess.run(
        ["git", "-C", str(dest), "symbolic-ref", "-q", "HEAD"],
        capture_output=True, text=True,
    )
    assert sym.returncode != 0  # --detach
    _git(repo, "worktree", "remove", "--force", str(dest), check=False)


def test_reconstruct_base_not_in_repo(tmp_path):
    repo = build_repo(tmp_path)
    patch_file = tmp_path / "p.diff"
    patch_file.write_text(make_patch(repo, FIX_BODY))
    dest = tmp_path / "wt"
    dest.mkdir()

    with pytest.raises(rk.RecheckError, match="base not in repo"):
        rk.reconstruct(str(repo), "1" * 40, str(patch_file), str(dest))


def test_reconstruct_apply_failure_names_step(tmp_path):
    repo = build_repo(tmp_path)
    sha = base_of(repo)
    bad = tmp_path / "bad.diff"
    bad.write_text("this is not a diff at all\n")
    dest = tmp_path / "wt"
    dest.mkdir()

    with pytest.raises(rk.RecheckError) as excinfo:
        rk.reconstruct(str(repo), sha, str(bad), str(dest))
    assert "apply" in str(excinfo.value).lower()
    _git(repo, "worktree", "remove", "--force", str(dest), check=False)


# ---------------------------------------------------------------- digest


@pytest.mark.parametrize(
    ("ref", "accepted"),
    [
        (GOOD_DIGEST, True),
        ("example/repo@" + "sha256:" + "0" * 64, True),
        ("busybox:latest", False),
        ("example/repo@sha256:" + "AB" * 32, False),
        ("example/repo@sha256:1234", False),
        ("", False),
    ],
)
def test_digest_ref_regex(ref, accepted):
    assert bool(rk._DIGEST_REF_RE.match(ref)) is accepted


def test_image_digest_refusal_before_anything_runs(tmp_path, monkeypatch):
    calls = []

    def boom(argv, *a, **kw):
        calls.append(list(argv))
        raise AssertionError("subprocess must not run for a refused image")

    monkeypatch.setattr(subprocess, "run", boom)
    dest = tmp_path / "d"
    dest.mkdir()
    with pytest.raises(rk.RecheckError, match="image must be pinned by digest"):
        rk.run_commands(str(dest), ["true"], image="busybox:latest", timeout_s=30)
    assert calls == []


# ---------------------------------------------------------------- run_commands


def test_run_commands_local_record_shape(tmp_path):
    dest = tmp_path / "d"
    dest.mkdir()
    recs = rk.run_commands(str(dest), ["echo hi", "exit 3"], timeout_s=60)
    assert len(recs) == 2
    ok, bad = recs
    assert ok["command"] == "echo hi"
    assert ok["rc"] == 0
    assert isinstance(ok["seconds"], (int, float)) and ok["seconds"] >= 0
    assert "hi" in ok["output_tail"]
    assert bad["rc"] == 3


def test_run_commands_output_tail_is_last_2000_chars(tmp_path):
    dest = tmp_path / "d"
    dest.mkdir()
    cmd = f'{PY} -c \'print("x" * 5000)\''
    recs = rk.run_commands(str(dest), [cmd], timeout_s=60)
    tail = recs[0]["output_tail"]
    assert len(tail) == 2000
    assert set(tail) <= {"x", "\n"}
    assert tail.startswith("x")


def test_local_tier_uses_bash_dash_c_and_no_bytecode(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, *a, **kw):
        calls.append((list(argv), kw))
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    dest = tmp_path / "d"
    dest.mkdir()
    rk.run_commands(str(dest), ["echo hi"], timeout_s=30)

    argv, kw = calls[0]
    assert argv == ["bash", "-c", "echo hi"]
    assert Path(kw["cwd"]) == dest
    assert kw["env"]["PYTHONDONTWRITEBYTECODE"] == "1"


def test_docker_missing_binary(tmp_path, monkeypatch):
    def no_docker(argv, *a, **kw):
        raise FileNotFoundError("No such file or directory: 'docker'")

    monkeypatch.setattr(subprocess, "run", no_docker)
    dest = tmp_path / "d"
    dest.mkdir()
    with pytest.raises(rk.RecheckError, match="docker not available"):
        rk.run_commands(str(dest), ["true"], image=GOOD_DIGEST, timeout_s=30)


def test_docker_invocation_shape_network_none(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, *a, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    dest = tmp_path / "d"
    dest.mkdir()
    rk.run_commands(str(dest), ["echo hi"], image=GOOD_DIGEST, timeout_s=30)

    assert calls[0] == [
        "docker", "run", "--rm", "--network", "none",
        "-v", f"{dest}:/w", "-w", "/w", GOOD_DIGEST,
        "bash", "-c", "echo hi",
    ]


def test_timeout_records_rc_null_and_timeout_flag(tmp_path):
    dest = tmp_path / "d"
    dest.mkdir()
    recs = rk.run_commands(str(dest), ["sleep 20"], timeout_s=0.5)
    assert recs[0]["rc"] is None
    assert recs[0].get("timeout") is True


# ---------------------------------------------------------------- recheck


def test_recheck_reproduced_when_both_pass(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.REPRODUCED
    assert report["commands"][0]["rc"] == 0
    assert report["original"] == {"pass": True, "status": "pass"}
    assert len(worktree_entries(repo)) == 1


def test_verifier_test_with_leading_log_lines_is_read(tmp_path):
    """VF-K23: a REAL verifier_test.json starts with ``[test] …`` log lines.

    The old plain ``json.load`` called that file unreadable, so every real run
    rechecked as UNVERIFIED. The last JSON object line is the verdict.
    """
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "done"},
    )
    (rd / "verifier_test.json").write_text(
        "[test] cmd: python3 -m pytest -q tests/unit/test_calc.py\n"
        "[test] rc=0 in 3.2s\n"
        + json.dumps({"pass": True, "status": "done", "post_rc": 0}) + "\n"
    )

    report = rk.recheck(str(rd), str(repo))

    assert report["status"] == rk.REPRODUCED, report["reason"]
    assert report["original"]["pass"] is True
    assert report["original"]["status"] == "done"


def test_recheck_diverged_when_original_pass_recheck_fails(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, MUL_BODY),
        {"pass": True, "status": "pass"},
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["commands"][0]["rc"] != 0
    assert report["status"] == rk.DIVERGED


def test_recheck_reproduced_when_both_fail(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, MUL_BODY),
        {"pass": False, "status": "fail"},
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["commands"][0]["rc"] != 0
    assert report["status"] == rk.REPRODUCED


@pytest.mark.parametrize(
    "original",
    [
        {"pass": True, "status": "unverified"},
        {"pass": True, "status": "abstain"},
        {"status": "pass"},
    ],
    ids=["unverified", "abstain", "no-pass-bool"],
)
def test_recheck_unverified_when_original_not_pass_or_fail(tmp_path, original):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY), original
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.UNVERIFIED
    assert "original verdict was not a pass or a fail" in report["reason"]


def test_recheck_timeout_is_unverified(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"}, commands=("sleep 20",),
    )
    report = rk.recheck(str(rd), str(repo), timeout_s=0.5)
    assert report["status"] == rk.UNVERIFIED
    assert report["commands"][0]["rc"] is None


@pytest.mark.parametrize(
    ("break_input", "needle"),
    [
        ("profile", "run_profile"),
        ("ref", "pre-implementer-ref"),
        ("ref-empty", "pre-implementer-ref"),
        ("verdict", "verifier_test"),
        ("patch", "patch"),
    ],
)
def test_missing_inputs_unverified_naming_input(tmp_path, break_input, needle):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    if break_input == "profile":
        (rd / "run_profile.json").unlink()
    elif break_input == "ref":
        (rd / "pre-implementer-ref").unlink()
    elif break_input == "ref-empty":
        (rd / "pre-implementer-ref").write_text("")
    elif break_input == "verdict":
        (rd / "verifier_test.json").unlink()
    else:
        (rd / "framework-edit.diff").unlink()

    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.UNVERIFIED
    assert needle.lower() in report["reason"].lower()
    assert (Path(rd) / "recheck.json").is_file()


def test_empty_verification_command_unverified(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"}, commands=(),
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.UNVERIFIED
    assert "command" in report["reason"].lower()


def test_first_non_empty_patch_file_used(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), "", {"pass": True, "status": "pass"},
    )
    (rd / "candidate.diff").write_text(make_patch(repo, FIX_BODY))
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.REPRODUCED
    assert str(report["patch"]).endswith("candidate.diff")


def test_report_all_keys_and_json_write(tmp_path):
    repo = build_repo(tmp_path)
    sha = base_of(repo)
    rd = build_run_dir(
        tmp_path / "case", sha, make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    report = rk.recheck(str(rd), str(repo))

    assert REPORT_KEYS <= set(report)
    assert report["schema"] == rk.SCHEMA
    assert report["tier"] == "local"
    assert report["image"] is None
    assert report["run_dir"] == str(rd)
    assert report["base"] == sha
    assert str(report["patch"]).endswith("framework-edit.diff")
    assert {"pass", "status"} <= set(report["original"])
    assert isinstance(report["checked_at"], str) and report["checked_at"]
    assert isinstance(report["commands"], list) and report["commands"]

    written = json.loads((Path(rd) / "recheck.json").read_text())
    assert written == report


def test_recheck_error_becomes_unverified_still_written(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", "1" * 40, make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.UNVERIFIED
    assert "base not in repo" in report["reason"]
    written = json.loads((Path(rd) / "recheck.json").read_text())
    assert written["status"] == rk.UNVERIFIED


def test_worktree_removed_even_after_error(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), "not a diff at all\n",
        {"pass": True, "status": "pass"},
    )
    report = rk.recheck(str(rd), str(repo))
    assert report["status"] == rk.UNVERIFIED

    assert len(worktree_entries(repo)) == 1
    meta = Path(repo) / ".git" / "worktrees"
    if meta.exists():
        assert not any(meta.iterdir())
    assert _git(repo, "status", "--porcelain").stdout == ""


def test_run_dir_gets_only_recheck_json(tmp_path):
    repo = build_repo(tmp_path)
    rd = build_run_dir(
        tmp_path / "case", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    before = {p.name: p.read_bytes() for p in Path(rd).iterdir()}
    rk.recheck(str(rd), str(repo))
    after = {p.name: p.read_bytes() for p in Path(rd).iterdir()}
    assert set(after) - set(before) == {"recheck.json"}
    for name, blob in before.items():
        assert after[name] == blob


# ---------------------------------------------------------------- CLI


def test_cli_help_exits_zero(tmp_path):
    result = run_cli(["--help"], cwd=tmp_path)
    assert result.returncode == 0
    for flag in ("--run-dir", "--target-repo", "--image", "--timeout"):
        assert flag in result.stdout


def test_cli_exit_codes_reproduced_diverged_unverified_usage(tmp_path):
    repo = build_repo(tmp_path)

    rd_ok = build_run_dir(
        tmp_path / "ok", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    result = run_cli(["--run-dir", rd_ok, "--target-repo", repo], cwd=tmp_path)
    assert result.returncode == 0
    assert "REPRODUCED" in result.stdout

    rd_div = build_run_dir(
        tmp_path / "div", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": False, "status": "fail"},
    )
    result = run_cli(["--run-dir", rd_div, "--target-repo", repo], cwd=tmp_path)
    assert result.returncode == 1
    assert "DIVERGED" in result.stdout

    rd_unpinned = build_run_dir(
        tmp_path / "unpinned", base_of(repo), make_patch(repo, FIX_BODY),
        {"pass": True, "status": "pass"},
    )
    result = run_cli(
        ["--run-dir", rd_unpinned, "--target-repo", repo,
         "--image", "busybox:latest"],
        cwd=tmp_path,
    )
    assert result.returncode == 3
    assert "digest" in (result.stdout + result.stderr).lower()

    result = run_cli([], cwd=tmp_path)
    assert result.returncode == 2
