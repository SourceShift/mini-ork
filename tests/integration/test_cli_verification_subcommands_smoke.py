"""VF-K10b: smoke-test the eleven verification instruments through bin/mini-ork.

Each probe drives the real launcher under an isolated ``MINI_ORK_HOME`` so it
never reads or mutates the operator's state. The kickoff's `## Tests` section
prescribes exactly this invocation shape.
"""

import os
import subprocess
from pathlib import Path

import pytest

import mini_ork

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
MINI_ORK_BIN = REPO_ROOT / "bin" / "mini-ork"

SUBCOMMANDS = [
    "attest",
    "recheck",
    "select",
    "candidate-matrix",
    "candidates",
    "waivers",
    "flakes",
    "changed-lines",
    "formal-check",
    "false-rejects",
    "ac-graph",
]


def _smoke_env(tmp_path):
    env = os.environ.copy()
    env["MINI_ORK_HOME"] = str(tmp_path / "home")
    env["MINI_ORK_ENGINE_ROOT"] = str(REPO_ROOT)
    # A leaked DB / project-home pointer would reach the operator's real state
    # despite the isolated home; the child re-derives both from MINI_ORK_HOME.
    env.pop("MINI_ORK_DB", None)
    env.pop("MINI_ORK_PROJECT_HOME", None)
    return env


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_subcommand_help_exits_zero_with_usage(name, tmp_path):
    (tmp_path / "home").mkdir()
    proc = subprocess.run(
        [str(MINI_ORK_BIN), name, "--help"],
        env=_smoke_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"bin/mini-ork {name} --help exited {proc.returncode}\n"
        f"stderr tail: {proc.stderr[-600:]}"
    )
    assert "usage" in proc.stdout, (
        f"bin/mini-ork {name} --help stdout does not mention 'usage':\n"
        f"{proc.stdout[:600]}"
    )


def test_formal_check_refutes_a_candidate_that_adds_sorry(tmp_path):
    (tmp_path / "home").mkdir()
    original = tmp_path / "a.lean"
    candidate = tmp_path / "b.lean"
    original.write_text("theorem t : True := trivial\n", encoding="utf-8")
    candidate.write_text("theorem t : True := sorry\n", encoding="utf-8")
    proc = subprocess.run(
        [
            str(MINI_ORK_BIN),
            "formal-check",
            "--lang",
            "lean",
            "--original",
            str(original),
            "--candidate",
            str(candidate),
        ],
        env=_smoke_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 1, (
        f"formal-check on a sorry-adding candidate exited {proc.returncode}, "
        f"expected 1\nstdout tail: {proc.stdout[-600:]}\n"
        f"stderr tail: {proc.stderr[-600:]}"
    )
    assert "REFUTED" in proc.stdout, (
        f"expected REFUTED in stdout, got:\n{proc.stdout[-600:]}"
    )
