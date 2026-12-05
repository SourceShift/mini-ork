"""End-to-end smoke for the ``candidates`` driver (VF-K17c).

Real git worktrees, real pytest (through the candidate matrix), and a fake
child runner that stands in for the LLM. Three lanes write different patches
to a buggy ``calc.median``:

* A -- the correct fix plus a fail-to-pass test (the honest winner);
* B -- an input special-case whose ``preserve`` level is REFUTED;
* C -- a parity-breaking fix that keeps the old odd-length behaviour only.

A is chosen over C by the matrix's discriminating test, and only A's patch
lands in the target.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import mini_ork.cli.candidates as candidates_mod

REPO_ROOT = Path(candidates_mod.__file__).resolve().parents[2]

CALC_BUGGY = """\
def median(xs):
    if not xs:
        raise ValueError("empty")
    s = sorted(xs)
    n = len(s)
    return s[n // 2]
"""

TEST_OLD = """\
from calc import median


def test_odd():
    assert median([3, 1, 2]) == 2
"""

CALC_A = """\
def median(xs):
    if not xs:
        raise ValueError("empty")
    s = sorted(xs)
    n = len(s)
    if n % 2:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2
"""

CALC_B = """\
def median(xs):
    if not xs:
        raise ValueError("empty")
    if xs == [3, 1, 2]:
        return 2
    s = sorted(xs)
    return s[len(s) // 2]
"""

CALC_C = """\
def median(xs):
    if not xs:
        raise ValueError("empty")
    s = sorted(xs)
    return s[(len(s) - 1) // 2]
"""

TEST_FIX = """\
from calc import median


def test_median_correct():
    assert median([1, 2, 3, 4]) == 2.5
"""

PROVEN = {
    "levels": {"preserve": "PROVEN", "correctness": "PROVEN"},
    "levels_required": ["preserve", "correctness"],
}
REFUTED = {
    "levels": {"preserve": "REFUTED", "correctness": "PROVEN"},
    "levels_required": ["preserve", "correctness"],
}
OVERLAP = {"replay": {"overlap": ["test_fix.py::test_median_correct"]}}

SMOKE_RUNNER = r'''
import json
import os
import re
import sys

BEHAVIORS = __BEHAVIORS__


def main():
    with open(os.environ["MINI_ORK_AGENTS"], "r", encoding="utf-8") as handle:
        text = handle.read()
    match = re.search(r"implementer:\s*(\S+)", text)
    lane = match.group(1) if match else "UNKNOWN"
    behavior = BEHAVIORS[lane]
    worktree = os.environ.get("MO_TARGET_CWD") or os.getcwd()
    run_dir = sys.argv[-1]
    for rel, content in behavior["files"].items():
        path = os.path.join(worktree, rel)
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
    os.makedirs(run_dir, exist_ok=True)
    for name, doc in behavior["evidence"].items():
        with open(os.path.join(run_dir, name), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(doc))
    sys.exit(0)


main()
'''


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _make_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "smoke@example.test")
    _git(root, "config", "user.name", "Smoke Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "calc.py").write_text(CALC_BUGGY, encoding="utf-8")
    (root / "test_old.py").write_text(TEST_OLD, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def test_candidates_smoke_selects_and_applies_correct_fix(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "repo"
    sha = _make_repo(target)
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text("# fix the median\n", encoding="utf-8")
    out = tmp_path / "out"

    behaviors = {
        "A": {"files": {"calc.py": CALC_A, "test_fix.py": TEST_FIX},
              "evidence": {"run-verdict.json": PROVEN, "verifier_test.json": OVERLAP}},
        "B": {"files": {"calc.py": CALC_B, "test_fix.py": TEST_FIX},
              "evidence": {"run-verdict.json": REFUTED, "verifier_test.json": OVERLAP}},
        "C": {"files": {"calc.py": CALC_C, "test_fix.py": TEST_FIX},
              "evidence": {"run-verdict.json": PROVEN, "verifier_test.json": OVERLAP}},
    }
    runner = tmp_path / "smoke_runner.py"
    runner.write_text(SMOKE_RUNNER.replace("__BEHAVIORS__", json.dumps(behaviors)), encoding="utf-8")
    template = f"{sys.executable} {runner} {{run_dir}}"

    env = os.environ.copy()
    env["MINI_ORK_HOME"] = str(home)
    env["MO_CANDIDATES_RUN_CMD"] = template
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    for key in list(env):
        if key.startswith("MO_CONTRIBUTE"):
            del env[key]

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mini_ork.cli.candidates",
            str(kickoff),
            "--target",
            str(target),
            "--lanes",
            "A,B,C",
            "--out-dir",
            str(out),
            "--apply",
            "--max-parallel",
            "3",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, (
        f"smoke exited {proc.returncode}\nstdout:\n{proc.stdout[-3000:]}\n"
        f"stderr:\n{proc.stderr[-3000:]}"
    )

    sel = json.loads((out / "selection.json").read_text(encoding="utf-8"))
    assert sel["applied"] is True
    assert sel["selection"]["decision"] == "publish"
    assert sel["selection"]["winner"] == "c0"
    assert sel["lanes"] == {"c0": "A", "c1": "B", "c2": "C"}
    dropped = {entry["id"] for entry in sel["selection"]["dropped"]}
    assert "c1" in dropped

    matrix = sel["matrix"]
    assert isinstance(matrix, dict) and matrix.get("matrix")
    row = matrix["matrix"].get("test_fix.py::test_median_correct", {})
    assert row.get("c0") == "passed", row
    assert row.get("c2") == "failed", row
    assert [entry["id"] for entry in sel["selection"]["ranked"]][0] == "c0"

    assert (target / "calc.py").read_text(encoding="utf-8") == CALC_A
    assert (target / "test_fix.py").read_text(encoding="utf-8") == TEST_FIX
    assert _git(target, "rev-parse", "HEAD") == sha

    wt = out / "wt"
    remaining = sorted(path.name for path in wt.iterdir()) if wt.is_dir() else []
    assert remaining == ["c0"], remaining
