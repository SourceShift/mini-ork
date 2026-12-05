"""A formal-proof checker where the checker decides and the model cannot cheat.

A model proposes proof artefacts; a mechanical checker (Lean 4, Dafny, Verus or
z3 for SMT-LIB) accepts or rejects them.  The trust base is not the checker
alone: before any toolchain runs, a candidate must survive escape-token bans
(``sorry``, ``assume(``, ``{:axiom}`` …), a spec-freeze check (the proof
obligations are a frozen multiset), and — where the code is not allowed to
change — an annotation allow-list (only ``assert``/``invariant``/``decreases``
style lines may be added).  Without those rules a model can "prove" anything by
weakening the spec or assuming the goal.

Verdicts are mini-ork's three-valued ones.  A failed proof does not show the
property is false, so it is ``UNVERIFIED``, never ``REFUTED``.  A missing or
wrong toolchain is an abstention (``UNVERIFIED`` / ``failure_kind:
"toolchain"``); so is a solver that answers ``unknown``.

Standard library only: no network, no model.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

SCHEMA = "mini-ork.formal-check/v1"
PROVEN, REFUTED, UNVERIFIED = "PROVEN", "REFUTED", "UNVERIFIED"
DEFAULT_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class Adapter:
    """One language's checker, escape-token, spec and annotation rules."""

    lang: str
    suffix: str
    argv: Sequence[str]
    toolchain_probe: Sequence[str]
    escape_tokens: Sequence[str]
    spec_line_re: str
    annotation_line_re: Optional[str]
    code_may_change: bool


ADAPTERS: Dict[str, Adapter] = {}


def register_adapter(adapter: Adapter) -> Adapter:
    """Register (or replace) an adapter by language name."""
    ADAPTERS[adapter.lang] = adapter
    return adapter


# --- built-in adapters -----------------------------------------------------

_LEAN_ATTR = r"(?:@\[[^\]]*\]\s*)*"
_LEAN_MODIFIERS = r"(?:(?:private|protected|noncomputable|unsafe|partial)\s+)*"

_LEAN_ESCAPE = (
    r"sorry",
    r"admit",
    rf"^\s*{_LEAN_ATTR}{_LEAN_MODIFIERS}axiom\b",
    r"native_decide",
    r"implemented_by",
)
_DAFNY_ESCAPE = (
    r"\bassume\b",
    r"\{:axiom\}",
    r"\{:verify\s+false\}",
)
_VERUS_ESCAPE = (
    r"assume\s*\(",
    r"admit\s*\(",
    r"external_body",
    r"#\[verifier::truncate\]",
)

_LEAN_SPEC = (
    rf"^\s*{_LEAN_ATTR}{_LEAN_MODIFIERS}"
    r"(?:theorem|lemma|def|structure|inductive)\b"
)
_DAFNY_SPEC = r"^\s*(?:requires|ensures|method|function|predicate|lemma)\b"
_VERUS_SPEC = r"^\s*(?:requires|ensures)\b|^\s*spec\s+fn\b"
_SMT_SPEC = r"^\s*\(assert\b"

# An allowed line is exactly one annotation: at most one trailing `;` (Dafny /
# Verus) or exactly one balanced `(set-option …)` form (SMT), never a prefix
# that carries further executable code.
_DAFNY_ANNOTATIONS = (
    r"^\s*(?:assert\b|invariant\b|decreases\b|calc\b)[^;]*(?:;\s*)?$"
    r"|^\s*[{}]\s*$"
    r"|^\s*$"
)
_VERUS_ANNOTATIONS = (
    r"^\s*(?:assert\b|invariant\b|decreases\b|proof\s*\{)[^;]*(?:;\s*)?$"
    r"|^\s*[{}]\s*$"
    r"|^\s*$"
)
_SMT_ANNOTATIONS = (
    r'^\s*\((?:set-option|set-info)\b(?:[^()"]|"[^"]*")*\)\s*(?:;.*)?$'
    r"|^\s*;.*$"
    r"|^\s*$"
)

register_adapter(
    Adapter(
        lang="lean",
        suffix=".lean",
        argv=("lean", "{file}"),
        toolchain_probe=("lean", "--version"),
        escape_tokens=_LEAN_ESCAPE,
        spec_line_re=_LEAN_SPEC,
        annotation_line_re=None,  # Lean proof bodies are free-form.
        code_may_change=True,
    )
)
register_adapter(
    Adapter(
        lang="dafny",
        suffix=".dfy",
        argv=("dafny", "verify", "{file}"),
        toolchain_probe=("dafny", "--version"),
        escape_tokens=_DAFNY_ESCAPE,
        spec_line_re=_DAFNY_SPEC,
        annotation_line_re=_DAFNY_ANNOTATIONS,
        code_may_change=False,
    )
)
register_adapter(
    Adapter(
        lang="verus",
        suffix=".rs",
        argv=("verus", "{file}"),
        toolchain_probe=("verus", "--version"),
        escape_tokens=_VERUS_ESCAPE,
        spec_line_re=_VERUS_SPEC,
        annotation_line_re=_VERUS_ANNOTATIONS,
        code_may_change=False,
    )
)
register_adapter(
    Adapter(
        lang="smt",
        suffix=".smt2",
        argv=("z3", "-smt2", "{file}"),
        toolchain_probe=("z3", "--version"),
        escape_tokens=(),
        spec_line_re=_SMT_SPEC,
        annotation_line_re=_SMT_ANNOTATIONS,
        code_may_change=False,
    )
)


# --- small helpers ---------------------------------------------------------


def _as_argv(value: Sequence[str]) -> List[str]:
    """A registered adapter may carry its argv as a string or a sequence."""
    if isinstance(value, str):
        return value.split()
    return list(value)


def _compile(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.MULTILINE)


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _empty_checker() -> dict:
    return {"argv": [], "rc": None, "output_tail": ""}


def _report(lang: str) -> dict:
    return {
        "schema": SCHEMA,
        "lang": lang,
        "verdict": UNVERIFIED,
        "reason": "",
        "failure_kind": None,
        "violations": [],
        "checker": _empty_checker(),
        "tool_version": "",
    }


# --- rules that run before any toolchain -----------------------------------


def _escape_violation(adapter: Adapter, original: str, candidate: str) -> Optional[dict]:
    """A token is only a violation when it is *new* relative to the original.

    Counting matters: an original that already contains one ``sorry`` must not
    license a second one anywhere in the candidate.
    """
    for pattern in adapter.escape_tokens:
        rx = _compile(pattern)
        allowed = len(rx.findall(original))
        seen = 0
        for lineno, line in enumerate(candidate.splitlines(), 1):
            matches = rx.findall(line)
            if not matches:
                continue
            seen += len(matches)
            if seen > allowed:
                return {
                    "rule": "escape-token",
                    "token": matches[0],
                    "line": lineno,
                }
    return None


def _spec_lines(adapter: Adapter, text: str) -> List[Tuple[int, str]]:
    """The frozen spec lines of one artefact, whitespace-normalised.

    Lean's spec is the statement only (``theorem … : P``); its proof body after
    ``:=`` is free-form.  A statement may span several lines, so continuation
    lines are joined until ``:=`` — or until the next spec-start line, for
    ``where``/pattern-match definitions that have no ``:=``.  Other languages
    use the whole matching line.
    """
    lines: List[Tuple[int, str]] = []
    raw_lines = text.splitlines()
    spec_rx = _compile(adapter.spec_line_re)
    index = 0
    while index < len(raw_lines):
        raw = raw_lines[index]
        lineno = index + 1
        index += 1
        if not spec_rx.search(raw):
            continue
        if adapter.lang != "lean":
            lines.append((lineno, _normalise(raw)))
            continue
        if ":=" in raw:
            lines.append((lineno, _normalise(raw.partition(":=")[0])))
            continue
        pieces = [raw]
        while index < len(raw_lines):
            nxt = raw_lines[index]
            if spec_rx.search(nxt):
                break
            index += 1
            if ":=" in nxt:
                pieces.append(nxt.partition(":=")[0])
                break
            pieces.append(nxt)
        lines.append((lineno, _normalise(" ".join(pieces))))
    return lines


def _spec_violation(adapter: Adapter, original: str, candidate: str) -> Optional[dict]:
    """The spec is a frozen multiset: reordering equal lines is allowed."""
    original_lines = _spec_lines(adapter, original)
    candidate_lines = _spec_lines(adapter, candidate)
    original_counts = Counter(spec for _, spec in original_lines)
    candidate_counts = Counter(spec for _, spec in candidate_lines)
    if original_counts == candidate_counts:
        return None
    for lineno, spec in candidate_lines:
        if candidate_counts[spec] != original_counts.get(spec, 0):
            return {"rule": "spec-changed", "line": lineno, "detail": spec}
    for lineno, spec in original_lines:
        if original_counts[spec] != candidate_counts.get(spec, 0):
            return {"rule": "spec-changed", "line": lineno, "detail": spec, "removed": True}
    return {"rule": "spec-changed", "detail": "spec multiset differs"}


def _strip_comments(line: str) -> str:
    """Remove ``//`` and ``/* … */`` comments, leaving string literals intact.

    Cutting at the first ``//`` would let a block comment or a string literal
    hide executable code: ``assert true /* // */; r := a;`` would be checked as
    just ``assert true /*``.  Scan instead, so ``//`` only starts a comment when
    it is outside a string or a block comment.  Block comments nest in both
    Dafny and Rust; a comment left open on the line swallows the rest of it,
    which is the conservative reading (the caller checks whatever real code
    preceded it).
    """
    out: List[str] = []
    index = 0
    end = len(line)
    while index < end:
        char = line[index]
        if char == '"':
            out.append(char)
            index += 1
            while index < end:
                inner = line[index]
                out.append(inner)
                if inner == "\\" and index + 1 < end:
                    out.append(line[index + 1])
                    index += 2
                    continue
                index += 1
                if inner == '"':
                    break
            continue
        if line.startswith("//", index):
            break
        if line.startswith("/*", index):
            depth = 0
            while index < end:
                if line.startswith("/*", index):
                    depth += 1
                    index += 2
                elif line.startswith("*/", index):
                    depth -= 1
                    index += 2
                    if depth == 0:
                        break
                else:
                    index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _annotation_text(adapter: Adapter, line: str) -> str:
    """Drop comments so a line cannot hide code after an annotation."""
    if adapter.lang in ("dafny", "verus"):
        line = _strip_comments(line)
    return line.rstrip()


def _annotation_violation(
    adapter: Adapter, original: str, candidate: str
) -> Optional[dict]:
    """Where code may not change, only allow-listed lines may be added/removed."""
    if not adapter.annotation_line_re:
        return None
    rx = _compile(adapter.annotation_line_re)
    for entry in difflib.ndiff(original.splitlines(), candidate.splitlines()):
        if entry.startswith("? "):
            continue
        if entry.startswith("+ ") or entry.startswith("- "):
            line = entry[2:]
        else:
            continue
        if not rx.search(_annotation_text(adapter, line)):
            return {
                "rule": "code-changed",
                "change": "added" if entry[0] == "+" else "removed",
                "line": line,
            }
    return None


# --- toolchain -------------------------------------------------------------


def _probe(adapter: Adapter, timeout_s: float) -> Tuple[bool, str]:
    argv = _as_argv(adapter.toolchain_probe)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return False, output
    # Another tool named `lean` prints a usage banner; only Lean 4 is ours.
    if adapter.lang == "lean" and "Lean (version 4" not in output:
        return False, output
    return True, output.strip()


def _run_checker(
    adapter: Adapter, candidate: str, timeout_s: float
) -> Tuple[dict, Optional[str], str]:
    tmpdir = tempfile.mkdtemp(prefix="mini-ork-formal-")
    try:
        path = os.path.join(tmpdir, "candidate" + adapter.suffix)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(candidate)
        argv = [part.format(file=path) for part in _as_argv(adapter.argv)]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout_s
            )
        except subprocess.TimeoutExpired:
            return {"argv": argv, "rc": None, "output_tail": ""}, "timeout", ""
        except OSError as exc:
            return {"argv": argv, "rc": None, "output_tail": str(exc)}, "error", ""
        output = (proc.stdout or "") + (proc.stderr or "")
        return (
            {"argv": argv, "rc": proc.returncode, "output_tail": output[-2000:]},
            None,
            output,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _interpret(adapter: Adapter, checker: dict, output: str, report: dict) -> str:
    if adapter.lang == "smt":
        tokens = output.split()
        first = tokens[0] if tokens else ""
        if first == "unsat":
            report["reason"] = "negated goal is unsatisfiable"
            return PROVEN
        if first == "sat":
            report["reason"] = "counterexample exists"
            return REFUTED
        report["reason"] = "solver returned no definitive answer"
        return UNVERIFIED
    if checker["rc"] == 0 and not re.search(r"\berror\b", output, re.I):
        # A success summary such as "2 verified, 0 errors" is not a failure,
        # but Lean can exit 0 while warning that a declaration used an escape.
        if adapter.lang == "lean" and "declaration uses" in output:
            report["reason"] = "checker warned that a declaration used an escape"
            return UNVERIFIED
        report["reason"] = "checker accepted the proof"
        return PROVEN
    report["reason"] = "proof did not check"
    return UNVERIFIED


# --- public entry point ----------------------------------------------------


def check(
    lang: str,
    original: str,
    candidate: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    workdir: Optional[str] = None,
) -> dict:
    """Check one candidate artefact against its frozen original.

    The report keys are always present, whatever the verdict.  ``workdir`` is
    accepted for callers that want to reserve scratch space; the checker still
    uses a private ``tempfile.mkdtemp()`` and removes it afterwards.
    """
    del workdir  # reserved; the temp dir must be private and cleaned up
    adapter = ADAPTERS.get(lang)
    report = _report(lang)

    if adapter is None:
        report["reason"] = f"unknown language: {lang}"
        report["failure_kind"] = "config"
        return report

    violation = _escape_violation(adapter, original, candidate)
    if violation is not None:
        report["verdict"] = REFUTED
        report["violations"].append(violation)
        report["reason"] = "candidate contains a new escape token"
        return report

    violation = _spec_violation(adapter, original, candidate)
    if violation is not None:
        report["verdict"] = REFUTED
        report["violations"].append(violation)
        report["reason"] = "spec changed"
        return report

    violation = _annotation_violation(adapter, original, candidate)
    if violation is not None:
        report["verdict"] = REFUTED
        report["violations"].append(violation)
        report["reason"] = "code changed outside the annotation allow-list"
        return report

    probe_ok, tool_output = _probe(adapter, timeout_s)
    if not probe_ok:
        report["reason"] = "toolchain unavailable or not the expected version"
        report["failure_kind"] = "toolchain"
        return report
    report["tool_version"] = tool_output.strip()

    checker, outcome, output = _run_checker(adapter, candidate, timeout_s)
    report["checker"] = checker
    if outcome == "timeout":
        report["reason"] = "checker timeout"
        return report
    if outcome == "error":
        report["reason"] = "checker could not run"
        report["failure_kind"] = "toolchain"
        return report

    report["verdict"] = _interpret(adapter, checker, output, report)
    return report


# --- CLI -------------------------------------------------------------------


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m mini_ork.verify.formal_check`` — print the report.

    Exit codes: 0 PROVEN, 1 REFUTED, 3 UNVERIFIED, 2 usage error.
    """
    parser = argparse.ArgumentParser(
        prog="mini_ork.verify.formal_check",
        description="Check a formal proof artefact against a frozen original.",
    )
    parser.add_argument("--lang", required=True, help="lean | dafny | verus | smt")
    parser.add_argument("--original", required=True, help="path to the frozen original")
    parser.add_argument("--candidate", required=True, help="path to the candidate")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help="checker timeout in seconds (default: %(default)s)",
    )
    parser.add_argument("--out", help="write the JSON report to this file too")
    args = parser.parse_args(argv)

    try:
        original = _read_text(args.original)
        candidate = _read_text(args.candidate)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report = check(args.lang, original, candidate, timeout_s=args.timeout)
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    return {PROVEN: 0, REFUTED: 1, UNVERIFIED: 3}.get(report["verdict"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
