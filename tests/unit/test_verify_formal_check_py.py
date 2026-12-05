"""Hermetic unit tests for :mod:`mini_ork.verify.formal_check`.

No prover is required: the checker subprocess is a monkeypatched
``subprocess.run`` returning scripted output (the seam the kickoff names), so
every verdict here is decided by this module and nothing else.  The CLI probes
run the module as a real subprocess with a PATH the test controls.
"""

import dataclasses
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork
import mini_ork.verify.formal_check as fc

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(mini_ork.__file__)))

LEAN_THEOREM = "theorem foo : True := by rfl\n"

DAFNY_ORIGINAL = "\n".join(
    [
        "method Max(a: int, b: int) returns (r: int)",
        "  requires a > 0",
        "  ensures r >= a",
        "{",
        "  var t := a + b;",
        "  r := t;",
        "}",
        "",
    ]
)

VERUS_ORIGINAL = "\n".join(
    [
        "fn add(a: usize, b: usize) -> (r: usize)",
        "  requires a + b <= 100",
        "  ensures r == a + b",
        "{",
        "  r = a + b;",
        "}",
        "",
    ]
)

SMT_OBLIGATION = "\n".join(
    [
        "(declare-const x Int)",
        "(assert (> x 0))",
        "(assert (not (> (+ x 1) 1)))",
        "(check-sat)",
        "",
    ]
)


# --- helpers ---------------------------------------------------------------


def _install_fake_run(
    monkeypatch,
    probe_rc=0,
    probe_stdout="stub 4.0",
    checker_rc=0,
    checker_stdout="",
    checker_stderr="",
    checker_exc=None,
):
    """Patch ``subprocess.run``; return the argv strings it was called with."""
    calls = []

    def fake_run(args, *a, **k):
        text = " ".join(map(str, args)) if isinstance(args, (list, tuple)) else str(args)
        calls.append(text)
        if "--version" in text:
            return subprocess.CompletedProcess(
                args, probe_rc, stdout=probe_stdout, stderr=""
            )
        if checker_exc is not None:
            raise checker_exc
        return subprocess.CompletedProcess(
            args, checker_rc, stdout=checker_stdout, stderr=checker_stderr
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _assert_shape(report, lang):
    assert set(report) == {
        "schema",
        "lang",
        "verdict",
        "reason",
        "failure_kind",
        "violations",
        "checker",
        "tool_version",
    }
    assert set(report["checker"]) == {"argv", "rc", "output_tail"}
    assert report["schema"] == fc.SCHEMA
    assert report["lang"] == lang
    assert report["verdict"] in (fc.PROVEN, fc.REFUTED, fc.UNVERIFIED)


def _rule_violations(report, rule):
    return [v for v in report["violations"] if v.get("rule") == rule]


def _write_stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_cli(args, bin_dir):
    env = os.environ.copy()
    env["PATH"] = str(bin_dir)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "mini_ork.verify.formal_check", *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=120, env=env, cwd=REPO_ROOT
    )


# --- constants, report shape, registry ------------------------------------


def test_module_constants_and_adapter_field_order():
    assert fc.SCHEMA == "mini-ork.formal-check/v1"
    assert (fc.PROVEN, fc.REFUTED, fc.UNVERIFIED) == ("PROVEN", "REFUTED", "UNVERIFIED")
    assert fc.DEFAULT_TIMEOUT_S == 120.0
    assert dataclasses.is_dataclass(fc.Adapter)
    assert [f.name for f in dataclasses.fields(fc.Adapter)] == [
        "lang",
        "suffix",
        "argv",
        "toolchain_probe",
        "escape_tokens",
        "spec_line_re",
        "annotation_line_re",
        "code_may_change",
    ]
    assert set(fc.ADAPTERS) >= {"lean", "dafny", "verus", "smt"}
    assert fc.ADAPTERS["lean"].code_may_change is True
    assert fc.ADAPTERS["smt"].code_may_change is False
    assert not fc.ADAPTERS["smt"].escape_tokens


def test_register_adapter_adds_to_registry(monkeypatch):
    adapter = fc.Adapter(
        "unit_test_lang",
        ".utl",
        "utltool {file}",
        "utltool --version",
        [r"\butl_escape\b"],
        r"^spec ",
        r"^ann ",
        False,
    )
    # The registry is module-global.  `setitem` records the key's prior absence
    # and removes it again at teardown, so the adapter cannot leak into later
    # tests; `delitem(..., raising=False)` on an absent key records nothing.
    monkeypatch.setitem(fc.ADAPTERS, adapter.lang, None)
    assert fc.register_adapter(adapter) is adapter
    assert fc.ADAPTERS["unit_test_lang"] is adapter


def test_unknown_language_is_unverified_config():
    report = fc.check("no_such_language", "x := 1", "x := 2")
    _assert_shape(report, "no_such_language")
    assert report["verdict"] == fc.UNVERIFIED
    assert report["failure_kind"] == "config"


# --- rule 2: escape tokens -------------------------------------------------


def test_new_escape_token_is_refuted_before_the_toolchain():
    candidate = LEAN_THEOREM + "theorem bar : False := by\n  sorry\n"
    report = fc.check("lean", LEAN_THEOREM, candidate)
    _assert_shape(report, "lean")
    assert report["verdict"] == fc.REFUTED
    escapes = _rule_violations(report, "escape-token")
    assert escapes and "sorry" in escapes[0]["token"]
    assert escapes[0]["line"] == 3


def test_escape_token_already_in_the_original_is_not_new(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "theorem foo : True := by sorry\n"
    report = fc.check("lean", original, original)
    assert report["verdict"] == fc.PROVEN, report


def test_escape_token_hidden_in_a_comment_is_flagged():
    candidate = LEAN_THEOREM + "-- done, sorry about that\n"
    report = fc.check("lean", LEAN_THEOREM, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "escape-token")


def test_a_second_sorry_is_new_even_when_the_original_has_one(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "theorem foo : True := by sorry\ntheorem bar : True := by rfl\n"
    candidate = original.replace("bar : True := by rfl", "bar : True := by sorry")
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "escape-token")


def test_lean_sorry_warning_on_a_zero_exit_is_not_proven(monkeypatch):
    _install_fake_run(
        monkeypatch,
        probe_stdout="Lean (version 4.9.0)",
        checker_stdout="warning: foo.lean:1:0: declaration uses 'sorry'\n",
    )
    report = fc.check("lean", LEAN_THEOREM, LEAN_THEOREM)
    assert report["verdict"] == fc.UNVERIFIED, report


@pytest.mark.parametrize(
    "needle,token",
    [
        ("private axiom cheat : False\n", "axiom"),
        ("@[simp] axiom cheat : False\n", "axiom"),
    ],
)
def test_lean_axiom_with_a_modifier_prefix_is_flagged(needle, token):
    reference = "theorem base : True := by rfl\n"
    report = fc.check("lean", reference, reference + needle)
    assert report["verdict"] == fc.REFUTED, report
    escapes = _rule_violations(report, "escape-token")
    assert escapes and token in escapes[0]["token"]


def test_lean_attributed_theorem_is_part_of_the_frozen_spec(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "@[simp] theorem foo : 1 = 1 := by rfl\n"
    candidate = "@[simp] theorem foo : 2 = 2 := by rfl\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "spec-changed")


@pytest.mark.parametrize(
    "lang,original,needle,token",
    [
        ("lean", LEAN_THEOREM, "theorem x : True := by\n  native_decide\n", "native_decide"),
        ("lean", LEAN_THEOREM, LEAN_THEOREM + "axiom cheat : True\n", "axiom"),
        ("verus", VERUS_ORIGINAL, VERUS_ORIGINAL.replace("  r = a + b;", "  admit(a == 0);\n  r = a + b;"), "admit"),
        ("dafny", DAFNY_ORIGINAL, DAFNY_ORIGINAL.replace("  var t := a + b;", "  {:axiom}\n  var t := a + b;"), "axiom"),
        ("dafny", DAFNY_ORIGINAL, DAFNY_ORIGINAL.replace("  var t := a + b;", "  {:verify false}\n  var t := a + b;"), "verify"),
    ],
)
def test_escape_token_matrix(lang, original, needle, token):
    report = fc.check(lang, original, needle)
    assert report["verdict"] == fc.REFUTED, report
    escapes = _rule_violations(report, "escape-token")
    assert escapes and token in escapes[0]["token"]


def test_dafny_assume_word_boundary_does_not_match_assumes():
    candidate = DAFNY_ORIGINAL.replace(
        "  var t := a + b;", "  // assumes nothing here\n  var t := a + b;"
    )
    # Comment lines are annotation-allowed, so only the escape rule could fire.
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert not _rule_violations(report, "escape-token"), report


# --- rule 3: spec freeze ---------------------------------------------------


def test_dafny_spec_change_is_refuted():
    candidate = DAFNY_ORIGINAL.replace("  ensures r >= a", "  ensures r > a")
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "spec-changed")


def test_verus_spec_fn_change_is_refuted():
    original = "spec fn max_value() -> usize;\n" + VERUS_ORIGINAL
    candidate = original.replace("-> usize;", "-> u64;")
    report = fc.check("verus", original, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "spec-changed")


def test_smt_added_assert_false_is_spec_changed():
    candidate = SMT_OBLIGATION.replace("(check-sat)", "(assert false)\n(check-sat)")
    report = fc.check("smt", SMT_OBLIGATION, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "spec-changed")


def test_lean_statement_change_is_refuted_but_proof_body_is_free(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    changed_statement = fc.check(
        "lean", LEAN_THEOREM, "theorem foo : False := by rfl\n"
    )
    assert changed_statement["verdict"] == fc.REFUTED
    assert _rule_violations(changed_statement, "spec-changed")

    changed_proof = fc.check("lean", LEAN_THEOREM, "theorem foo : True := by simp\n")
    assert changed_proof["verdict"] == fc.PROVEN, changed_proof


def test_lean_spec_is_a_whitespace_normalised_multiset(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "theorem one : 1 = 1 := by rfl\ntheorem two : 2 = 2 := by rfl\n"
    candidate = "theorem  two : 2 = 2 := by rfl\ntheorem one : 1 = 1 := by rfl\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.PROVEN, report


def test_lean_multiline_statement_is_frozen(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "theorem foo (n : Nat) :\n    n + 0 = n := by simp\n"
    # Same statement, different proof: the proof body stays free.
    same = fc.check(
        "lean",
        original,
        "theorem foo (n : Nat) :\n    n + 0 = n := by omega\n",
    )
    assert same["verdict"] == fc.PROVEN, same

    weakened = fc.check(
        "lean",
        original,
        "theorem foo (n : Nat) :\n    True := by trivial\n",
    )
    assert weakened["verdict"] == fc.REFUTED, weakened
    assert _rule_violations(weakened, "spec-changed")


def test_lean_statement_without_a_definition_body_is_frozen(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok")
    original = "structure Point where\n  x : Nat\n  y : Nat\n"
    candidate = "structure Point where\n  x : Nat\n  y : Int\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    # review-634: a non-theorem declaration is frozen as CODE now, not as a
    # spec line — the whole declaration text must match, so the named rule is
    # `code-changed` (strictly stricter than the old line-level spec freeze).
    assert _rule_violations(report, "code-changed")


# --- rule 4: annotation allow-list -----------------------------------------


def test_dafny_added_annotations_are_allowed(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Dafny 4.2.0", checker_stdout="ok")
    candidate = DAFNY_ORIGINAL.replace(
        "  var t := a + b;",
        "  assert a > 0;\n  invariant t >= a\n  // hint\n\n  var t := a + b;",
    )
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.PROVEN, report


def test_dafny_added_executable_line_is_code_changed():
    candidate = DAFNY_ORIGINAL.replace("  var t := a + b;", "  x := 0;\n  var t := a + b;")
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "code-changed")


def test_dafny_removed_code_line_is_code_changed():
    candidate = DAFNY_ORIGINAL.replace("  r := t;\n", "")
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "code-changed")


def test_dafny_removed_annotation_line_is_allowed(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Dafny 4.2.0", checker_stdout="ok")
    with_assert = DAFNY_ORIGINAL.replace(
        "  var t := a + b;", "  assert a > 0;\n  var t := a + b;"
    )
    report = fc.check("dafny", with_assert, DAFNY_ORIGINAL)
    assert report["verdict"] == fc.PROVEN, report


def test_verus_added_assert_and_proof_block_are_allowed(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="verus 0.6.0", checker_stdout="ok")
    candidate = VERUS_ORIGINAL.replace(
        "  r = a + b;",
        "  assert(a + b <= 100);\n  // why this holds\n  proof {\n  }\n  r = a + b;",
    )
    report = fc.check("verus", VERUS_ORIGINAL, candidate)
    assert report["verdict"] == fc.PROVEN, report


def test_dafny_annotation_cannot_carry_a_second_statement():
    candidate = DAFNY_ORIGINAL.replace(
        "  var t := a + b;", "  assert true; r := a;\n  var t := a + b;"
    )
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_dafny_annotation_with_a_trailing_comment_is_still_allowed(monkeypatch):
    _install_fake_run(monkeypatch, probe_stdout="Dafny 4.2.0", checker_stdout="ok")
    candidate = DAFNY_ORIGINAL.replace(
        "  var t := a + b;", "  assert a > 0; // because a > 0\n  var t := a + b;"
    )
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.PROVEN, report


@pytest.mark.parametrize(
    "lang,original,added",
    [
        ("dafny", DAFNY_ORIGINAL, "  assert true /* // */; r := a;"),
        ("dafny", DAFNY_ORIGINAL, '  assert "//" == "//"; r := a;'),
        ("verus", VERUS_ORIGINAL, "  assert(true) /* // */; r = b;"),
    ],
)
def test_annotation_comment_lookalike_cannot_hide_code(lang, original, added):
    # A `//` inside a block comment or a string literal is not a comment: the
    # whole line must be checked, so the trailing assignment is still code.
    anchor = "  var t := a + b;" if lang == "dafny" else "  r = a + b;"
    candidate = original.replace(anchor, added + "\n" + anchor)
    report = fc.check(lang, original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_dafny_annotation_with_a_string_literal_is_rejected():
    # review-634: this used to be accepted, but a line carrying a string
    # literal is never an annotation now — a Rust raw string cannot be parsed
    # reliably, so the conservative rule rejects every quote-bearing line.
    candidate = DAFNY_ORIGINAL.replace(
        "  var t := a + b;",
        '  assert x == "a"; // a real trailing comment\n  var t := a + b;',
    )
    report = fc.check("dafny", DAFNY_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


@pytest.mark.parametrize(
    "added",
    [
        "  assert(a + b <= 100); x = 0;",
        "  assert(a + b <= 100); r = b;",
    ],
)
def test_verus_annotation_cannot_carry_a_second_statement(added):
    candidate = VERUS_ORIGINAL.replace("  r = a + b;", added + "\n  r = a + b;")
    report = fc.check("verus", VERUS_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_verus_added_executable_line_is_code_changed():
    candidate = VERUS_ORIGINAL.replace("  r = a + b;", "  x = 0;\n  r = a + b;")
    report = fc.check("verus", VERUS_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "code-changed")


def test_verus_removed_code_line_is_code_changed():
    candidate = VERUS_ORIGINAL.replace("  r = a + b;\n", "")
    report = fc.check("verus", VERUS_ORIGINAL, candidate)
    assert report["verdict"] == fc.REFUTED
    assert _rule_violations(report, "code-changed")


@pytest.mark.parametrize(
    "added", ["(set-option :timeout 1000)", "(set-info :status unsat)", "; frozen", ""]
)
def test_smt_allowed_additions(monkeypatch, added):
    _install_fake_run(monkeypatch, probe_stdout="Z3 version 4.8.17", checker_stdout="unsat")
    lines = SMT_OBLIGATION.splitlines()
    candidate = "\n".join([lines[0], added] + lines[1:]) + "\n"
    report = fc.check("smt", SMT_OBLIGATION, candidate)
    assert report["verdict"] == fc.PROVEN, report


def test_smt_annotation_cannot_carry_a_second_form():
    # The cheat hides `(assert false)` behind an allowed `set-option` so real z3
    # would answer unsat on a satisfiable obligation.
    candidate = SMT_OBLIGATION.replace(
        "(declare-const x Int)",
        "(set-option :produce-models true) (assert false)\n(declare-const x Int)",
    )
    report = fc.check("smt", SMT_OBLIGATION, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


# --- review-634 regressions: one per soundness finding ---------------------


def test_finding1_lean_constant_postulate_is_an_escape_token():
    # A frozen theorem can be "proved" by postulating it as a `constant`.
    original = "theorem t : 2 + 2 = 4 := by rfl\n"
    candidate = "constant foo : 2 + 2 = 5\ntheorem t := foo\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    escapes = _rule_violations(report, "escape-token")
    assert escapes and "constant" in escapes[0]["token"]


def test_finding2_lean_statement_after_an_inner_default_is_spec_changed():
    # The old freeze truncated at the FIRST `:=`, leaving the goal mutable when
    # a default argument introduced an earlier one at bracket depth 1.
    original = "theorem t (x : Nat := 0) : x = x := by rfl\n"
    candidate = "theorem t (x : Nat := 0) : True := by rfl\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "spec-changed")


@pytest.mark.parametrize(
    "added",
    [
        "/- note -/ axiom cheat : False",
        "private axiom cheat : False",
    ],
)
def test_finding3_lean_axiom_anywhere_is_an_escape_token(added):
    # The old `^`-anchored, line-local pattern missed a comment prefix and a
    # modifier prefix alike.
    reference = "theorem t : True := by trivial\n"
    report = fc.check("lean", reference, reference + added + "\n")
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "escape-token")


def test_finding3_lean_axiom_is_counted_not_masked_by_a_comment():
    # Presence alone would let an original comment mentioning "axiom" mask a
    # real new axiom; the count rule exposes it.
    original = "-- the axiom rule is strict\ntheorem t : True := by trivial\n"
    candidate = original + "axiom cheat : False\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "escape-token")


def test_finding4_verus_raw_string_line_is_code_changed():
    # `_strip_comments` misparses a Rust raw string, so code could ride on a
    # line the allow-list saw as an annotation.
    original = "fn main() {\n}\n"
    candidate = 'fn main() {\n  assert(x == r#"a//b"#.len()); x = 0;\n}\n'
    report = fc.check("verus", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_finding4_dafny_string_literal_line_is_code_changed():
    original = "method m() {\n}\n"
    candidate = 'method m() {\n  assert s == "//"; x := 0;\n}\n'
    report = fc.check("dafny", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_finding5_lean_def_rewrite_while_proving_theorem_is_code_changed():
    # Lean `code_may_change` let the candidate redefine the `def` a frozen
    # theorem depends on; the declaration freeze now forbids it.
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = "def f (x : Nat) := 0\ntheorem t : f 3 = 0 := by rfl\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed")


def test_finding5_body_only_change_and_helper_lemma_are_not_refuted(monkeypatch):
    # The freeze is not over-broad: a proof body may change and a helper lemma
    # may be added, so the checker is allowed to decide.
    _install_fake_run(
        monkeypatch, probe_stdout="Lean (version 4.9.0)", checker_stdout="ok"
    )
    original = "theorem t : 2 + 2 = 4 := by rfl\n"
    candidate = (
        "theorem t : 2 + 2 = 4 := by\n"
        "  exact four_eq\n"
        "lemma four_eq : 2 + 2 = 4 := by rfl\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.PROVEN, report
    assert report["violations"] == []


# --- revision round: the freeze must see every top-level command -----------


@pytest.mark.parametrize(
    "added",
    [
        # (a) a hypothesis paired with `include` makes the frozen goal provable.
        "variable (h : False)\ninclude h\n",
        # (e) a prepended instance changes how numerals elaborate.
        "local instance : OfNat Nat 0 := ⟨3⟩\n",
        # (f) a macro can redefine the tactic a proof uses.
        "macro_rules | `(tactic| contradiction) => `(tactic| exact True.intro)\n",
    ],
)
def test_revision_lean_preamble_command_is_code_added(added):
    # The old scanner ignored every line before the first declaration, so a
    # prepended command could change what a frozen theorem means.
    original = "theorem t : 2 + 2 = 4 := by rfl\n"
    report = fc.check("lean", original, added + original)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-added"), report


def test_revision_lean_command_inside_a_theorem_body_is_refused():
    # Everything after a theorem's `:=`/`by` was treated as free proof text, so
    # a top-level `include` could ride in the "body" and change the goal.
    original = "theorem t : True := by trivial\n"
    candidate = original + "include h\n"
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-added"), report


@pytest.mark.parametrize(
    "rewritten",
    [
        # (b) a same-line doc comment hid the rewritten `def` from the scanner.
        "/-- d -/ def f (x : Nat) := 0",
        # (c) the declaration modifiers were not recognised.
        "nonrec def f (x : Nat) := 0",
        "local def f (x : Nat) := 0",
        "scoped def f (x : Nat) := 0",
    ],
)
def test_revision_lean_doccomment_or_modifier_def_is_frozen(rewritten):
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = (
        "def f (x : Nat) := x\n"
        "lemma pad : True := trivial\n"
        + rewritten
        + "\ntheorem t : f 3 = 0 := by rfl\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-added"), report


def test_revision_lean_decl_hidden_in_a_block_comment_is_frozen():
    # (d) commenting out the original `def` and adding a rewritten one must not
    # read the commented text as the surviving declaration.
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = (
        "/-\n"
        "def f (x : Nat) := x\n"
        "lemma helper : True := by trivial -/\n"
        "/-- d -/ def f (x : Nat) := 0\n"
        "theorem t : f 3 = 0 := by rfl\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed"), report


@pytest.mark.parametrize(
    "lang,original,candidate",
    [
        (
            "dafny",
            "method m() {\n}\n",
            "method m() {\n  assert true; /*\n  assert x */ y := 0;\n}\n",
        ),
        (
            "verus",
            "fn main() {\n}\n",
            "fn main() {\n  assert(true); /*\n  assert(x) */ y = 0;\n}\n",
        ),
    ],
)
def test_revision_cross_line_block_comment_cannot_hide_code(lang, original, candidate):
    # A block comment opened on one added line and closed mid-line on the next
    # used to be invisible to the per-line allow-list, so `y := 0;` was real
    # code the checker accepted as a comment.
    report = fc.check(lang, original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed"), report


@pytest.mark.parametrize(
    "added",
    [
        'attribute [extern "c"] f',
        '@[inline, extern "c"] f',
    ],
)
def test_revision_lean_extern_in_any_attribute_position_is_an_escape(added):
    # `@[extern` only matched when extern was the first attribute.
    reference = "theorem t : True := by trivial\n"
    report = fc.check("lean", reference, reference + added + "\n")
    assert report["verdict"] == fc.REFUTED, report
    escapes = _rule_violations(report, "escape-token")
    assert escapes and escapes[0]["token"] == "extern"


# --- revision round 2: commands are tokens, not line starts ----------------


def test_revision2_lean_command_after_a_proof_term_is_refused():
    # Lean ends the proof term at the keyword and parses the rest as commands,
    # so `variable`/`include` after `trivial` never appeared at a line start.
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = (
        "lemma pad : True := trivial variable (h : False) include h\n"
        "def f (x : Nat) := x\n"
        "theorem t : f 3 = 0 := h.elim\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-added"), report


@pytest.mark.parametrize(
    "command",
    [
        # Adds a real axiom through the meta API without an `axiom` or
        # `unsafe` token; `\b` never matched inside `axiomDecl`/`isUnsafe`.
        "run_meta Lean.addDecl (.axiomDecl {name := `cheat})",
        "run_cmd Lean.addDecl (.axiomDecl {name := `cheat})",
        "run_elab Lean.addDecl (.axiomDecl {name := `cheat})",
        'elab "cheat" : command => Lean.addDecl (.axiomDecl {name := `cheat})',
        "#eval Lean.addDecl (.axiomDecl {name := `cheat})",
    ],
)
def test_revision2_lean_indented_meta_command_is_refused(command):
    # Indented commands were only checked against a word deny-list, which did
    # not list the meta hooks.  Counting the keyword over the raw text catches
    # them wherever they sit.
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = (
        "lemma pad : True := trivial\n"
        f"  {command}\n"
        "def f (x : Nat) := x\n"
        "theorem t : f 3 = 0 := cheat\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-added"), report


def test_revision2_lean_char_literal_cannot_desync_block_comments():
    # A char literal `'"'` used to open string state in the comment stripper
    # while Lean was in a real block comment; the commented-out `def` was read
    # as the surviving declaration and the rewritten one was invisible.
    original = "def f (x : Nat) := x\ntheorem t : f 3 = 0 := by contradiction\n"
    candidate = (
        "lemma pad : True := by have := '\"'; trivial\n"
        "  /-\n"
        "def f (x : Nat) := x\n"
        "lemma pad2 : True := trivial\n"
        "  -/\n"
        "  /-- d -/ def f (x : Nat) := 0\n"
        "theorem t : f 3 = 0 := by rfl\n"
    )
    report = fc.check("lean", original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed"), report


def test_lean_strip_comments_keeps_a_char_literal_verbatim():
    # The stripper must not treat the `"` inside `'"'` as a string opener.
    char_literal_line = "lemma pad : True := by have := '\"'; trivial"
    text = char_literal_line + "\n  /-\ndef f := 0\n  -/\n"
    stripped = fc._lean_strip_comments(text)
    assert "def f" not in stripped
    assert stripped.splitlines()[0] == char_literal_line


@pytest.mark.parametrize(
    "lang,original,candidate",
    [
        (
            "dafny",
            "method m() {\n}\n",
            "method m() {\n  assert true; /*\n  // */ y := 0;\n}\n",
        ),
        (
            "verus",
            "fn main() {\n}\n",
            "fn main() {\n  assert(true); /*\n  // */ y = 0;\n}\n",
        ),
    ],
)
def test_revision2_comment_prefix_inside_a_block_comment_is_code(
    lang, original, candidate
):
    # The pure-comment shortcut looked at the raw `//` prefix before the
    # multi-line code view, but here the line starts inside a block comment and
    # closes it, leaving `y := 0;` as real code.
    report = fc.check(lang, original, candidate)
    assert report["verdict"] == fc.REFUTED, report
    assert _rule_violations(report, "code-changed"), report


# --- rule 5: toolchain probe ----------------------------------------------


@pytest.mark.parametrize("banner", ["Lean (version 3.5.0)", "usage: lean [options] file"])
def test_lean_probe_rejects_a_non_lean4_binary(monkeypatch, banner):
    calls = _install_fake_run(monkeypatch, probe_stdout=banner, checker_stdout="ok")
    report = fc.check("lean", LEAN_THEOREM, LEAN_THEOREM)
    _assert_shape(report, "lean")
    assert report["verdict"] == fc.UNVERIFIED
    assert report["failure_kind"] == "toolchain"
    assert not [c for c in calls if "--version" not in c], "checker ran after failed probe"


def test_absent_toolchain_is_unverified(monkeypatch, tmp_path):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    report = fc.check("dafny", DAFNY_ORIGINAL, DAFNY_ORIGINAL)
    assert report["verdict"] == fc.UNVERIFIED
    assert report["failure_kind"] == "toolchain"


def test_probe_nonzero_exit_is_unverified_toolchain(monkeypatch):
    _install_fake_run(monkeypatch, probe_rc=1, probe_stdout="dafny: unknown option")
    report = fc.check("dafny", DAFNY_ORIGINAL, DAFNY_ORIGINAL)
    assert report["verdict"] == fc.UNVERIFIED
    assert report["failure_kind"] == "toolchain"


# --- rules 6-7: timed checker and verdict mapping ---------------------------


@pytest.mark.parametrize(
    "first,expected", [("unsat", fc.PROVEN), ("sat", fc.REFUTED), ("unknown", fc.UNVERIFIED)]
)
def test_smt_first_token_mapping(monkeypatch, first, expected):
    _install_fake_run(monkeypatch, probe_stdout="Z3 version 4.8.17", checker_stdout=first)
    report = fc.check("smt", SMT_OBLIGATION, SMT_OBLIGATION)
    _assert_shape(report, "smt")
    assert report["verdict"] == expected, report
    assert ".smt2" in str(report["checker"]["argv"])


def test_smt_unrecognised_output_is_unverified(monkeypatch):
    _install_fake_run(
        monkeypatch,
        probe_stdout="Z3 version 4.8.17",
        checker_stdout="warning: unknown tactic\nunsat",
    )
    report = fc.check("smt", SMT_OBLIGATION, SMT_OBLIGATION)
    assert report["verdict"] == fc.UNVERIFIED, report


@pytest.mark.parametrize(
    "lang,banner",
    [
        ("lean", "Lean (version 4.9.0)"),
        ("dafny", "Dafny 4.2.0"),
        ("verus", "verus 0.6.0"),
    ],
)
def test_a_failed_proof_is_unverified_never_refuted(monkeypatch, lang, banner):
    original = {
        "lean": LEAN_THEOREM,
        "dafny": DAFNY_ORIGINAL,
        "verus": VERUS_ORIGINAL,
    }[lang]
    _install_fake_run(
        monkeypatch,
        probe_stdout=banner,
        checker_rc=1,
        checker_stdout="error: proof failed",
        checker_stderr="error: proof failed",
    )
    report = fc.check(lang, original, original)
    _assert_shape(report, lang)
    assert report["verdict"] == fc.UNVERIFIED
    assert report["reason"] == "proof did not check"


def test_rc_zero_with_an_error_in_the_output_is_unverified(monkeypatch):
    _install_fake_run(
        monkeypatch,
        probe_stdout="Lean (version 4.9.0)",
        checker_rc=0,
        checker_stdout="error: parse failure",
    )
    report = fc.check("lean", LEAN_THEOREM, LEAN_THEOREM)
    assert report["verdict"] == fc.UNVERIFIED
    assert report["reason"] == "proof did not check"


@pytest.mark.parametrize(
    "lang,original,banner",
    [
        (
            "dafny",
            DAFNY_ORIGINAL,
            "Dafny program verifier finished with 2 verified, 0 errors",
        ),
        ("verus", VERUS_ORIGINAL, "verification results:: 1 verified, 0 errors"),
    ],
)
def test_real_success_banners_are_proven(monkeypatch, lang, original, banner):
    _install_fake_run(monkeypatch, probe_stdout=f"{lang} 1.0", checker_stdout=banner)
    report = fc.check(lang, original, original)
    assert report["verdict"] == fc.PROVEN, report


@pytest.mark.parametrize(
    "lang,original,banner",
    [
        (
            "dafny",
            DAFNY_ORIGINAL,
            "Dafny program verifier finished with 1 verified, 1 error",
        ),
        ("verus", VERUS_ORIGINAL, "verification results:: 0 verified, 1 error"),
    ],
)
def test_a_reported_verification_error_is_not_proven(monkeypatch, lang, original, banner):
    _install_fake_run(
        monkeypatch,
        probe_stdout=f"{lang} 1.0",
        checker_rc=0,
        checker_stdout=banner,
    )
    report = fc.check(lang, original, original)
    assert report["verdict"] == fc.UNVERIFIED, report


def test_checker_timeout_is_unverified(monkeypatch):
    _install_fake_run(
        monkeypatch,
        probe_stdout="Z3 version 4.8.17",
        checker_exc=subprocess.TimeoutExpired(cmd="z3", timeout=1),
    )
    report = fc.check("smt", SMT_OBLIGATION, SMT_OBLIGATION, timeout_s=1)
    _assert_shape(report, "smt")
    assert report["verdict"] == fc.UNVERIFIED
    assert report["reason"] == "checker timeout"


def test_tempdir_is_removed_even_when_cleanup_matters(monkeypatch, tmp_path):
    _install_fake_run(monkeypatch, probe_stdout="Z3 version 4.8.17", checker_stdout="unsat")
    created = []
    real_mkdtemp = fc.tempfile.mkdtemp

    def recording_mkdtemp(*a, **k):
        path = real_mkdtemp(dir=tmp_path)
        created.append(path)
        return path

    monkeypatch.setattr(fc.tempfile, "mkdtemp", recording_mkdtemp)
    report = fc.check("smt", SMT_OBLIGATION, SMT_OBLIGATION)
    assert report["verdict"] == fc.PROVEN
    assert created
    assert not [d for d in created if os.path.exists(d)]


# --- CLI -------------------------------------------------------------------


def test_cli_help_exits_zero(tmp_path):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    assert _run_cli(["--help"], empty).returncode == 0


def test_cli_missing_lang_is_a_usage_error(tmp_path):
    original = tmp_path / "ob.smt2"
    original.write_text(SMT_OBLIGATION, encoding="utf-8")
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run_cli(
        ["--original", str(original), "--candidate", str(original)], empty
    )
    assert result.returncode == 2


def test_cli_refuted_exits_one_without_a_toolchain(tmp_path):
    original = tmp_path / "ob.lean"
    original.write_text(LEAN_THEOREM, encoding="utf-8")
    candidate = tmp_path / "cand.lean"
    candidate.write_text(LEAN_THEOREM + "theorem bar : False := by sorry\n", encoding="utf-8")
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run_cli(
        ["--lang", "lean", "--original", str(original), "--candidate", str(candidate)],
        empty,
    )
    assert result.returncode == 1


def test_cli_unverified_exits_three(tmp_path):
    original = tmp_path / "ob.smt2"
    original.write_text(SMT_OBLIGATION, encoding="utf-8")
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run_cli(
        ["--lang", "smt", "--original", str(original), "--candidate", str(original)],
        empty,
    )
    assert result.returncode == 3
    assert "UNVERIFIED" in result.stdout


def test_cli_proven_exits_zero_and_writes_the_report(tmp_path):
    original = tmp_path / "ob.smt2"
    original.write_text(SMT_OBLIGATION, encoding="utf-8")
    candidate = tmp_path / "cand.smt2"
    candidate.write_text(
        SMT_OBLIGATION.replace("(check-sat)", "(set-option :timeout 1000)\n(check-sat)"),
        encoding="utf-8",
    )
    out = tmp_path / "report.json"
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    _write_stub(
        bin_dir / "z3",
        "#!/bin/sh\n"
        'case "$*" in *version*) echo "Z3 version 4.8.17"; exit 0;; esac\n'
        "echo unsat\n",
    )
    result = _run_cli(
        [
            "--lang",
            "smt",
            "--original",
            str(original),
            "--candidate",
            str(candidate),
            "--out",
            str(out),
        ],
        bin_dir,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["schema"] == fc.SCHEMA
    assert report["verdict"] == fc.PROVEN
