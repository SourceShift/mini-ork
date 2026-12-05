"""Integration smoke for VF-K22: the real code-fix test verifier records the
exact patch it judged to ``candidate.diff``, and ``mini_ork.verify.recheck``
reproduces the run from it.

A scratch git repo carries a buggy tracked module; the candidate fixes it in
the working tree AND adds a new untracked test that exercises the fix (the
shape that `git diff HEAD` alone would record as a partial patch). The verifier
is run as a subprocess, exactly as the engine runs it, then the real recheck
rebuilds the base plus ``candidate.diff`` in a throwaway worktree and re-runs
the run's verification command.

Hermetic: scratch repo, scratch ``MINI_ORK_HOME``, no network, no credentials.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFIER = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"
RUN_ID = "k22-smoke"

FIX_MARKER = "+    return a + b"
UNTRACKED_TEST = "tests/test_calc.py"
TEST_CMD = (
    shlex.quote(sys.executable) + " -m pytest -q -p no:cacheprovider tests"
)
BASELINE_PAYLOAD_KEYS = [
    "base_rc", "error_summary", "evidence_path", "pass",
    "post_rc", "replay", "verifier",
]


def _git(repo, *args):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _scratch_repo(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    if subprocess.run(
        ["git", "-C", str(repo), "init", "-q", "-b", "main"],
        capture_output=True,
    ).returncode != 0:
        subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True)
    _git(repo, "config", "user.email", "smoke@example.invalid")
    _git(repo, "config", "user.name", "smoke")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / ".gitignore").write_text("ignored.txt\n__pycache__/\n*.pyc\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # The candidate: a tracked fix plus a NEW untracked test that exercises it.
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / UNTRACKED_TEST).write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )

    home = tmp_path / "engine-home"
    run_dir = home / "runs" / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "pre-implementer-ref").write_text(base_sha + "\n")
    return repo, home, run_dir, base_sha


def _verifier_env(home: Path):
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("MINI_ORK_", "MO_", "PYTEST")):
            del env[key]
    env["MINI_ORK_HOME"] = str(home)
    env["MINI_ORK_RUN_ID"] = RUN_ID
    env["MINI_ORK_TEST_CMD"] = TEST_CMD
    env["MO_SUITE_ADEQUACY"] = "0"
    env["MO_CODEFIX_CERTIFY"] = "0"
    env["MO_SUITE_STRENGTHEN"] = "0"
    env["MO_CHANGED_LINES"] = "0"
    env["MO_FLAKE_REGISTRY"] = "0"
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _run_verifier(repo: Path, home: Path, extra=None):
    env = _verifier_env(home)
    if extra:
        env.update(extra)
    proc = subprocess.run(
        [sys.executable, str(VERIFIER)],
        cwd=str(repo), env=env, capture_output=True, text=True, timeout=240,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    assert lines, (
        f"verifier printed no JSON payload: rc={proc.returncode}\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    return proc, json.loads(lines[-1])


def test_verifier_records_candidate_diff_and_recheck_reproduces(tmp_path):
    repo, home, run_dir, _base_sha = _scratch_repo(tmp_path)

    proc, payload = _run_verifier(repo, home)
    assert proc.returncode == 0, (
        f"verifier rc={proc.returncode}\nstdout={proc.stdout[-2000:]}\n"
        f"stderr={proc.stderr[-2000:]}"
    )
    assert payload["pass"] is True, payload["error_summary"]

    diff = run_dir / "candidate.diff"
    assert diff.is_file(), f"verifier wrote no {diff}"
    text = diff.read_text(errors="replace")
    assert UNTRACKED_TEST in text, "new untracked test missing from candidate.diff"
    assert FIX_MARKER in text, "tracked fix missing from candidate.diff"

    # recheck inputs: the emitted payload is the original verdict, the profile
    # names the same pytest command, and pre-implementer-ref is already there.
    (run_dir / "verifier_test.json").write_text(proc.stdout.strip() + "\n")
    (run_dir / "run_profile.json").write_text(
        json.dumps({"verification_command": [TEST_CMD]})
    )
    recheck = subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.recheck",
         "--run-dir", str(run_dir), "--target-repo", str(repo)],
        cwd=str(REPO_ROOT),
        env={**{k: v for k, v in os.environ.items()
                if not k.startswith(("MINI_ORK_", "MO_", "PYTEST"))},
             "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True, text=True, timeout=300,
    )
    assert recheck.returncode == 0, (
        f"recheck rc={recheck.returncode}\nstdout={recheck.stdout[-2000:]}\n"
        f"stderr={recheck.stderr[-2000:]}"
    )
    report = json.loads(recheck.stdout)
    assert report["status"] == "REPRODUCED", report.get("reason")
    assert report["patch"].endswith("candidate.diff"), report["patch"]


def test_payload_byte_identical_with_knob_off(tmp_path):
    """The recorder adds no payload key: default-on and knob-off JSON match."""
    repo, home, _run_dir, _base_sha = _scratch_repo(tmp_path)

    default_run, payload = _run_verifier(repo, home)
    knob_off_run, _ = _run_verifier(
        repo, home, extra={"MO_CODEFIX_CANDIDATE_DIFF": "0"}
    )

    assert default_run.returncode == 0, default_run.stderr[-2000:]
    assert knob_off_run.returncode == 0, knob_off_run.stderr[-2000:]
    assert default_run.stdout == knob_off_run.stdout, (
        "payload differs between the recorder's default-on and disabled runs"
    )
    assert sorted(payload.keys()) == BASELINE_PAYLOAD_KEYS, payload.keys()
