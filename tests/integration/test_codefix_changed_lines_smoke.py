"""Integration smoke for VF-K9: the real code-fix test verifier records a
``changed_lines`` block after a replay pass.

A scratch git repo carries a committed buggy ``calc.add`` and a fail-to-pass
test; a second commit makes the recorded pre-implementer ref a strict ancestor
of HEAD (the ordinary uncommitted-diff state a real run measures against); the
fix stays in the working tree. The verifier is run as a subprocess, exactly as
the engine runs it.

With ``coverage`` importable the measurement is MEASURED and the fail-to-pass
test shows up in ``overlap_touching``; without it the block is UNVERIFIED with
``would_block`` false. Either way the verifier's ``pass`` is unchanged, and off
mode leaves the payload without the block.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import mini_ork

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
VERIFIER = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"
RUN_ID = "cl-smoke"

BUGGY = "def add(a, b):\n    return 0\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _commit(repo, message):
    _git(repo, "-c", "user.email=smoke@example.invalid",
         "-c", "user.name=smoke", "-c", "commit.gpgsign=false",
         "commit", "-q", "-m", message)


def _scratch_repo(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    (repo / "calc.py").write_text(BUGGY, encoding="utf-8")
    (repo / "test_calc.py").write_text(TEST, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _commit(repo, "buggy base")
    base_ref = _git(repo, "rev-parse", "HEAD")
    # A later commit so the recorded ref is a STRICT ancestor of HEAD — the
    # state a real run's replay builds its base from.
    (repo / ".gitignore").write_text("__pycache__/\n.coverage\n",
                                     encoding="utf-8")
    _git(repo, "add", "-A")
    _commit(repo, "engine noise")
    # The fix itself stays uncommitted in the working tree.
    (repo / "calc.py").write_text(FIXED, encoding="utf-8")

    home = tmp_path / "engine-home"
    run_dir = home / "runs" / RUN_ID
    run_dir.mkdir(parents=True)
    (run_dir / "pre-implementer-ref").write_text(base_ref + "\n",
                                                 encoding="utf-8")
    return repo, home


def _run_verifier(repo, home, mode):
    env = dict(os.environ)
    env["MINI_ORK_HOME"] = str(home)
    env["MINI_ORK_RUN_ID"] = RUN_ID
    env["MINI_ORK_RUN_DIR"] = str(home / "runs" / RUN_ID)
    env["MINI_ORK_TEST_CMD"] = (
        shlex.quote(sys.executable) + " -m pytest -p no:cacheprovider"
    )
    env["MO_SUITE_ADEQUACY"] = "0"
    env["MO_CODEFIX_CERTIFY"] = "0"
    env["MO_FLAKE_REGISTRY"] = "0"
    env["MO_CHANGED_LINES"] = mode
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT)]
        + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    proc = subprocess.run(
        [sys.executable, str(VERIFIER)],
        cwd=str(repo), env=env, capture_output=True, text=True, timeout=540,
    )
    lines = [line for line in proc.stdout.splitlines()
             if line.strip().startswith("{")]
    assert lines, ("verifier printed no JSON payload:\n"
                   + proc.stdout + proc.stderr)
    return proc.returncode, json.loads(lines[-1])


def test_real_verifier_subprocess_records_changed_lines(tmp_path):
    repo, home = _scratch_repo(tmp_path)

    rc, payload = _run_verifier(repo, home, "shadow")
    assert rc == 0, payload
    assert payload["pass"] is True
    assert "changed_lines" in payload, payload.get("error_summary")
    block = payload["changed_lines"]

    if importlib.util.find_spec("coverage") is not None:
        assert block["status"] == "MEASURED", block
        assert block["would_block"] is False
        overlap = (payload.get("replay") or {}).get("overlap") or []
        assert block["overlap_touching"], block
        assert set(block["overlap_touching"]) <= set(overlap)
        assert any(tid.endswith("::test_add") for tid in block["overlap_touching"])
    else:
        assert block["status"] == "UNVERIFIED", block
        assert block["would_block"] is False
        assert "coverage" in block["reason"], block

    # Off mode: same verdict, and the block stays out of the payload.
    rc0, payload0 = _run_verifier(repo, home, "0")
    assert rc0 == 0
    assert payload0["pass"] == payload["pass"]
    assert "changed_lines" not in payload0
