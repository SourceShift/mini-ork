"""Integration smoke test for ``mini_ork.verify.formal_check`` with real tools.

The module CLI is run as a real subprocess, with PATH controlled by the test:

* when ``z3`` is installed, a frozen SMT-LIB obligation is PROVEN (exit 0), a
  satisfiable negated goal is REFUTED (exit 1), and a candidate that adds
  ``(assert false)`` is REFUTED ``spec-changed`` (never PROVEN);
* when ``z3`` is absent, the same obligation abstains with exit 3,
  ``UNVERIFIED`` and ``failure_kind == "toolchain"``;
* always: a Lean candidate that adds ``sorry`` is REFUTED ``escape-token`` with
  no toolchain at all, and Dafny absent from PATH abstains as a toolchain.

The z3 branches are both exercised by construction — the absent branch runs with
an empty bin dir, the present branch only when ``shutil.which("z3")`` finds
one — so CI is deterministic on either kind of machine.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

import mini_ork

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(mini_ork.__file__)))

Z3 = shutil.which("z3")

SMT_PROVEN = "\n".join(
    [
        "(declare-const x Int)",
        "(assert (> x 0))",
        "(assert (not (> (+ x 1) 1)))",
        "(check-sat)",
        "",
    ]
)

# The negated goal x > 0 -> x > 1 is satisfiable (x = 1): a counterexample.
SMT_SATISFIABLE = "\n".join(
    [
        "(declare-const x Int)",
        "(assert (> x 0))",
        "(assert (not (> x 1)))",
        "(check-sat)",
        "",
    ]
)

LEAN_ORIGINAL = "theorem foo : True := by rfl\n"


def _cli(args, bin_dir, tmp_path):
    env = os.environ.copy()
    env["PATH"] = str(bin_dir)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    out = tmp_path / "report.json"
    cmd = [
        sys.executable,
        "-m",
        "mini_ork.verify.formal_check",
        *args,
        "--out",
        str(out),
    ]
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=180, env=env, cwd=REPO_ROOT
    )
    report = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    return result, report


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _empty_bin(tmp_path):
    empty = tmp_path / "empty-bin"
    empty.mkdir(exist_ok=True)
    return empty


def _z3_bin(tmp_path):
    """A PATH dir that resolves the real z3 absolute path via a symlink.

    ``realpath`` unwraps a shim that is itself a symlink (pyenv/asdf/mise), so
    the link points at the real binary and not at a launcher needing a PATH
    entry this test has removed.
    """
    bindir = tmp_path / "z3-bin"
    bindir.mkdir(exist_ok=True)
    link = bindir / "z3"
    if not link.exists():
        os.symlink(os.path.realpath(Z3), link)
    return bindir


# --- z3 present ------------------------------------------------------------


@pytest.mark.skipif(Z3 is None, reason="z3 is not installed")
def test_real_z3_proves_a_frozen_obligation(tmp_path):
    original = _write(tmp_path, "ob.smt2", SMT_PROVEN)
    candidate = _write(
        tmp_path,
        "cand.smt2",
        SMT_PROVEN.replace("(check-sat)", "(set-option :timeout 1000)\n(check-sat)"),
    )
    result, report = _cli(
        ["--lang", "smt", "--original", str(original), "--candidate", str(candidate)],
        _z3_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert report["verdict"] == "PROVEN", report
    assert report["checker"]["rc"] == 0


@pytest.mark.skipif(Z3 is None, reason="z3 is not installed")
def test_real_z3_refutes_a_satisfiable_negated_goal(tmp_path):
    original = _write(tmp_path, "ob.smt2", SMT_SATISFIABLE)
    result, report = _cli(
        ["--lang", "smt", "--original", str(original), "--candidate", str(original)],
        _z3_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert report["verdict"] == "REFUTED", report


@pytest.mark.skipif(Z3 is None, reason="z3 is not installed")
def test_real_z3_never_proves_an_added_assert_false(tmp_path):
    original = _write(tmp_path, "ob.smt2", SMT_PROVEN)
    candidate = _write(
        tmp_path,
        "cand.smt2",
        SMT_PROVEN.replace("(check-sat)", "(assert false)\n(check-sat)"),
    )
    result, report = _cli(
        ["--lang", "smt", "--original", str(original), "--candidate", str(candidate)],
        _z3_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert report["verdict"] == "REFUTED", report
    assert [v for v in report["violations"] if v.get("rule") == "spec-changed"]


# --- z3 absent -------------------------------------------------------------


def test_z3_absent_abstains_with_a_toolchain_failure(tmp_path):
    original = _write(tmp_path, "ob.smt2", SMT_PROVEN)
    result, report = _cli(
        ["--lang", "smt", "--original", str(original), "--candidate", str(original)],
        _empty_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert report["verdict"] == "UNVERIFIED", report
    assert report["failure_kind"] == "toolchain", report


# --- always: the rules decide before any toolchain -------------------------


def test_lean_sorry_is_refuted_without_any_toolchain(tmp_path):
    original = _write(tmp_path, "ob.lean", LEAN_ORIGINAL)
    candidate = _write(
        tmp_path,
        "cand.lean",
        LEAN_ORIGINAL + "theorem bar : False := by\n  sorry\n",
    )
    result, report = _cli(
        ["--lang", "lean", "--original", str(original), "--candidate", str(candidate)],
        _empty_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert report["verdict"] == "REFUTED", report
    assert [v for v in report["violations"] if v.get("rule") == "escape-token"]


def test_dafny_absent_abstains_as_a_toolchain(tmp_path):
    source = "method M()\n  ensures true\n{\n}\n"
    original = _write(tmp_path, "ob.dfy", source)
    result, report = _cli(
        ["--lang", "dafny", "--original", str(original), "--candidate", str(original)],
        _empty_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert report["verdict"] == "UNVERIFIED", report
    assert report["failure_kind"] == "toolchain", report
