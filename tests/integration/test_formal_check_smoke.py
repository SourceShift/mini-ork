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


# --- review-634 rule cases: decided before any toolchain -------------------

RULE_CASES = [
    # finding 1: a postulated constant is an escape token
    (
        "finding-1-constant",
        "lean",
        "theorem t : 2 + 2 = 4 := by rfl\n",
        "constant foo : 2 + 2 = 5\ntheorem t := foo\n",
        "escape-token",
    ),
    # finding 2: the statement after an inner `:=` is still frozen
    (
        "finding-2-inner-default",
        "lean",
        "theorem t (x : Nat := 0) : x = x := by rfl\n",
        "theorem t (x : Nat := 0) : True := by rfl\n",
        "spec-changed",
    ),
    # finding 3: an `axiom` hides behind a same-line prefix or exceeds a count
    (
        "finding-3-prefixed-axiom",
        "lean",
        "theorem t : True := by trivial\n",
        "theorem t : True := by trivial\n/- note -/ axiom cheat : False\n",
        "escape-token",
    ),
    # finding 4: a Verus raw string is never an annotation
    (
        "finding-4-verus-raw-string",
        "verus",
        "fn main() {\n}\n",
        'fn main() {\n  assert(x == r#"a//b"#.len()); x = 0;\n}\n',
        "code-changed",
    ),
    # finding 4: a Dafny string literal is never an annotation
    (
        "finding-4-dafny-string",
        "dafny",
        "method m() {\n}\n",
        'method m() {\n  assert s == "//"; x := 0;\n}\n',
        "code-changed",
    ),
    # finding 5: rewriting the def a frozen theorem depends on is refused
    (
        "finding-5-def-rewrite",
        "lean",
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n",
        "def f (x : Nat) := 0\ntheorem t : f 3 = 0 := by rfl\n",
        "code-changed",
    ),
    # revision: a prepended Lean command may not change a frozen theorem
    (
        "revision-preamble-command",
        "lean",
        "theorem t : 2 + 2 = 4 := by rfl\n",
        "variable (h : False)\ninclude h\ntheorem t : 2 + 2 = 4 := by rfl\n",
        "code-added",
    ),
    # revision: a doc-comment or modifier does not hide a rewritten declaration
    (
        "revision-docstring-def-rewrite",
        "lean",
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n",
        "def f (x : Nat) := x\nlemma pad : True := trivial\n"
        "/-- d -/ def f (x : Nat) := 0\n"
        "theorem t : f 3 = 0 := by rfl\n",
        "code-added",
    ),
    # revision: a block comment spanning lines may not hide Dafny code
    (
        "revision-cross-line-block-comment",
        "dafny",
        "method m() {\n}\n",
        "method m() {\n  assert true; /*\n  assert x */ y := 0;\n}\n",
        "code-changed",
    ),
    # revision: extern is an escape token in any attribute position
    (
        "revision-extern-attribute",
        "lean",
        "theorem t : True := by trivial\n",
        'theorem t : True := by trivial\nattribute [extern "c"] f\n',
        "escape-token",
    ),
    # revision 2: a command after a proof term is still a command
    (
        "revision2-same-line-command",
        "lean",
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n",
        "lemma pad : True := trivial variable (h : False) include h\n"
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := h.elim\n",
        "code-added",
    ),
    # revision 2: an indented meta command is not proof text
    (
        "revision2-indented-run-meta",
        "lean",
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n",
        "lemma pad : True := trivial\n"
        "  run_meta Lean.addDecl (.axiomDecl {name := `cheat})\n"
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := cheat\n",
        "code-added",
    ),
    # revision 2: a char literal cannot desync the comment stripper
    (
        "revision2-char-literal-comment",
        "lean",
        "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n",
        "lemma pad : True := by have := '\"'; trivial\n"
        "  /-\ndef f (x : Nat) := x\nlemma pad2 : True := trivial\n  -/\n"
        "  /-- d -/ def f (x : Nat) := 0\n"
        "theorem t : f 3 = 0 := by rfl\n",
        "code-changed",
    ),
    # revision 2: a `//` line inside a block comment can add code
    (
        "revision2-comment-prefix-in-block-comment",
        "dafny",
        "method m() {\n}\n",
        "method m() {\n  assert true; /*\n  // */ y := 0;\n}\n",
        "code-changed",
    ),
]


@pytest.mark.parametrize(
    "case_id,lang,original_text,candidate_text,rule",
    RULE_CASES,
    ids=[case[0] for case in RULE_CASES],
)
def test_review_634_rule_cases_exit_refuted(
    case_id, lang, original_text, candidate_text, rule, tmp_path
):
    original = _write(tmp_path, "original.txt", original_text)
    candidate = _write(tmp_path, "candidate.txt", candidate_text)
    result, report = _cli(
        ["--lang", lang, "--original", str(original), "--candidate", str(candidate)],
        _empty_bin(tmp_path),
        tmp_path,
    )
    assert result.returncode == 1, (case_id, result.stdout + result.stderr)
    assert report["verdict"] == "REFUTED", (case_id, report)
    assert [v for v in report["violations"] if v.get("rule") == rule], (case_id, report)
