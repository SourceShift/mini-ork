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
# `nonrec` (no recursion), `local` and `scoped` are declaration modifiers too:
# `local instance …` and `nonrec def …` are declarations like any other, so the
# scanner must see them (review-634 finding 5 hides a rewritten `def` behind
# them).  A same-line `/-- doc -/` needs no entry here because declarations are
# scanned on comment-stripped text.
_LEAN_MODIFIERS = (
    r"(?:(?:private|protected|noncomputable|unsafe|partial|local|scoped|nonrec)\s+)*"
)

# Escape tokens are matched anywhere on the raw text and compared by count
# (see ``_escape_violation``): no ``^`` anchor, no line-locality.  ``constant``
# and ``opaque`` postulate a term just like ``axiom``; ``extern`` ties a
# declaration to an uninterpreted implementation — matched as a bare word so
# ``attribute [extern "c"] f`` and ``@[inline, extern "c"]`` count too, not
# only ``@[extern``; ``unsafe`` and ``debug.skipKernelTC`` opt out of the
# kernel.  ``decreasing_by sorry`` is already covered by the ``sorry`` entry.
_LEAN_ESCAPE = (
    r"sorry",
    r"admit",
    r"\baxiom\b",
    r"\bconstant\b",
    r"\bopaque\b",
    r"native_decide",
    r"implemented_by",
    r"\bextern\b",
    r"\bunsafe\b",
    r"debug\.skipKernelTC",
)
_DAFNY_ESCAPE = (
    r"\bassume\b",
    r"\{:axiom\}",
    r"\{:verify\s+false\}",
    r"\{:extern",
)
_VERUS_ESCAPE = (
    r"assume\s*\(",
    r"admit\s*\(",
    r"external_body",
    r"#\[verifier::truncate\]",
    r"#\[verifier::external",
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


# --- Lean declaration-level freeze ----------------------------------------

# A declaration starts at a line whose first token, after optional attributes
# and modifiers, is one of these keywords.  ``unsafe`` is also an escape token;
# it is accepted here only so the declaration scanner can see the whole
# declaration and compare it.
_LEAN_DECL_KINDS = (
    "theorem",
    "lemma",
    "def",
    "abbrev",
    "instance",
    "structure",
    "inductive",
    "class",
    "axiom",
    "constant",
    "opaque",
    "example",
)
_LEAN_DECL_START = re.compile(
    rf"^\s*{_LEAN_ATTR}{_LEAN_MODIFIERS}"
    rf"({'|'.join(_LEAN_DECL_KINDS)})\b"
)
_LEAN_NAME = re.compile(
    r"\s*([A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*)"
)
_LEAN_OPEN = frozenset("([{⟨")
_LEAN_CLOSE = frozenset(")]}⟩")
# Bracket depth at which a declaration's statement can be split from its proof.
_LEAN_THEOREM_KINDS = frozenset({"theorem", "lemma", "example"})


def _split_lean_signature(chunk: str) -> Tuple[str, str]:
    """Split a theorem/lemma/example at its depth-0 ``:=`` or `` by``.

    The inner ``:=`` of a default argument or a ``let`` sits at bracket depth
    one or more, so the split never happens there: the whole statement is the
    frozen signature.  Everything after the split is the free proof body.
    """
    depth = 0
    index = 0
    end = len(chunk)
    while index < end:
        char = chunk[index]
        if char in _LEAN_OPEN:
            depth += 1
        elif char in _LEAN_CLOSE:
            if depth > 0:
                depth -= 1
        elif depth == 0:
            if chunk.startswith(":=", index):
                return chunk[:index].rstrip(), chunk[index + 2 :].lstrip()
            if (
                chunk.startswith("by", index)
                and (index == 0 or chunk[index - 1].isspace())
                and (
                    index + 2 >= end
                    or not (chunk[index + 2].isalnum() or chunk[index + 2] == "_")
                )
            ):
                return chunk[:index].rstrip(), chunk[index:].lstrip()
        index += 1
    return chunk.rstrip(), ""


@dataclass(frozen=True)
class _LeanDecl:
    """One top-level Lean declaration and the line span it occupies."""

    lineno: int  # 0-based index of the declaration's first line
    end: int  # 0-based index one past its last line
    kind: str
    name: str
    signature: str
    body: str


# A Lean char literal is short: ``'a'``, ``'\\n'``, ``'\\u{1F600}'``, ``'"'``.
# The bound only limits how far a stray apostrophe is searched for a closing
# quote; anything longer is not a literal and falls through as plain text.
_LEAN_CHAR_LITERAL_MAX = 12


def _lean_char_literal_end(text: str, index: int) -> Optional[int]:
    """Index one past a Lean char literal starting at ``index``, else ``None``.

    A ``'`` that follows an identifier character is an apostrophe inside a name
    (``h'``), not a literal.  A literal must close on the same line; treating
    ``'"'`` as an ordinary character is what keeps a quote inside a char
    literal from putting the scanner into string state across the lines of a
    real block comment (review-634, finding 5).
    """
    if index > 0 and (text[index - 1].isalnum() or text[index - 1] in "_'"):
        return None
    cursor = index + 1
    limit = min(len(text), index + _LEAN_CHAR_LITERAL_MAX)
    while cursor < limit:
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "\n":
            return None
        if char == "'":
            return cursor + 1
        cursor += 1
    return None


def _lean_strip_comments(text: str) -> str:
    """Blank out Lean comments while preserving every line and column.

    Nested ``/- … -/`` block comments and ``--`` line comments become spaces;
    string and char literals are copied verbatim so a ``--`` or ``/-`` inside
    one does not start a comment.  Newlines are preserved, so line numbers and
    columns — and therefore the declaration scanner — still line up with the
    raw file.  Removing block comments across lines is what stops commented-out
    code from being read as a declaration (and a candidate from hiding the
    original declaration inside a comment while adding a rewritten one).
    """
    out: List[str] = []
    index = 0
    end = len(text)
    while index < end:
        char = text[index]
        if char == "'":
            literal_end = _lean_char_literal_end(text, index)
            if literal_end is not None:
                out.append(text[index:literal_end])
                index = literal_end
                continue
        if char == '"':
            out.append(char)
            index += 1
            while index < end:
                inner = text[index]
                out.append(inner)
                if inner == "\\" and index + 1 < end:
                    out.append(text[index + 1])
                    index += 2
                    continue
                index += 1
                if inner == '"':
                    break
            continue
        if text.startswith("--", index):
            while index < end and text[index] != "\n":
                out.append(" ")
                index += 1
            continue
        if text.startswith("/-", index):
            depth = 0
            while index < end:
                if text.startswith("/-", index):
                    depth += 1
                    out.append("  ")
                    index += 2
                elif text.startswith("-/", index):
                    depth -= 1
                    out.append("  ")
                    index += 2
                    if depth == 0:
                        break
                else:
                    out.append("\n" if text[index] == "\n" else " ")
                    index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _lean_parse(text: str) -> List[_LeanDecl]:
    """Split comment-free ``text`` into declarations with their line spans.

    Pure and deterministic.  Detection is a first-token keyword after
    attributes/modifiers, and each declaration runs until the next declaration
    starts or end of file.  For theorems, lemmas and examples the signature
    stops at the depth-zero ``:=`` or `` by``; for every other kind the frozen
    signature is the whole declaration text and the body is empty.
    """
    lines = text.splitlines()
    starts: List[Tuple[int, "re.Match[str]"]] = []
    for lineno, line in enumerate(lines):
        match = _LEAN_DECL_START.match(line)
        if match:
            starts.append((lineno, match))

    decls: List[_LeanDecl] = []
    for position, (lineno, match) in enumerate(starts):
        end = starts[position + 1][0] if position + 1 < len(starts) else len(lines)
        chunk = "\n".join(lines[lineno:end])
        kind = match.group(1)
        rest = chunk[match.end() :]
        name = ""
        if kind != "example":
            name_match = _LEAN_NAME.match(rest)
            if name_match:
                name = name_match.group(1)
        if kind in _LEAN_THEOREM_KINDS:
            signature, body = _split_lean_signature(chunk)
        else:
            signature, body = chunk.rstrip(), ""
        decls.append(_LeanDecl(lineno, end, kind, name, signature, body))
    return decls


def _lean_decls(text: str) -> List[Tuple[str, str, str, str]]:
    """Parse ``text`` into ``(kind, name, signature, body)`` declarations.

    Comments are removed first, so commented-out code is not a declaration.
    Pure and deterministic; a heuristic scanner, not a Lean parser (see
    :func:`_lean_parse`).
    """
    return [
        (decl.kind, decl.name, decl.signature, decl.body)
        for decl in _lean_parse(_lean_strip_comments(text))
    ]


# Non-declaration top-level commands whose presence can change how a frozen
# declaration elaborates.  A line that starts one of these is frozen even when
# indented (Lean does not require commands inside a `namespace` to start at
# column 0), so `variable`, `include`, `macro_rules` or a shadowing `namespace`
# cannot ride in a theorem's free proof body.
_LEAN_COMMAND_WORDS = frozenset(
    {
        "attribute",
        "deriving",
        "end",
        "export",
        "import",
        "include",
        "local",
        "macro",
        "macro_rules",
        "namespace",
        "noncomputable",
        "notation",
        "open",
        "partial",
        "private",
        "protected",
        "scoped",
        "section",
        "set_option",
        "syntax",
        "unsafe",
        "universe",
        "variable",
    }
)


def _lean_is_command_line(line: str) -> bool:
    """A line that can only be read as a top-level command, not as proof."""
    stripped = line.strip()
    if not stripped:
        return False
    if not line[0].isspace():
        # At column 0 any non-declaration line starts a new top-level command.
        return True
    return stripped.split(maxsplit=1)[0] in _LEAN_COMMAND_WORDS


# Every declaration or command keyword that can change how a frozen theorem
# elaborates, counted over the RAW text exactly like escape tokens.  A line
# scan is not enough: Lean ends a proof term at a command keyword, so
# `lemma pad : True := trivial variable (h : False) include h` parses the
# `variable`/`include` as commands after the lemma, and an indented command
# (`  run_meta Lean.addDecl …`) is a command too even when its first word is
# not on the deny-list.  `theorem` and `lemma` are absent because added helper
# lemmas are allowed.  Counting raw text (comments included, as the escape
# tokens do) means a candidate that merely repeats one of these words in a
# comment is refused as well — the conservative direction: a false refusal is
# recoverable, a false proof is not.
_LEAN_KEYWORD_TOKENS = (
    "def",
    "abbrev",
    "instance",
    "structure",
    "inductive",
    "class",
    "example",
    "mutual",
    "attribute",
    "deriving",
    "export",
    "import",
    "include",
    "omit",
    "local",
    "scoped",
    "macro",
    "macro_rules",
    "syntax",
    "declare_syntax_cat",
    "notation",
    "infix",
    "infixl",
    "infixr",
    "prefix",
    "postfix",
    "elab",
    "elab_rules",
    "namespace",
    "section",
    "end",
    "open",
    "set_option",
    "universe",
    "variable",
    "run_cmd",
    "run_elab",
    "run_meta",
    "run_tac",
    "initialize",
    "builtin_initialize",
    "#eval",
    "noncomputable",
    "private",
    "protected",
    "partial",
    "nonrec",
)


def _lean_keyword_pattern(word: str) -> "re.Pattern[str]":
    """A word-boundary pattern; ``#eval`` cannot take a leading ``\\b`` (the
    ``#`` is already non-word, so a space before it is not a boundary)."""
    prefix = "" if word.startswith("#") else r"\b"
    return re.compile(prefix + re.escape(word) + r"\b")


def _lean_keyword_violation(original: str, candidate: str) -> Optional[dict]:
    """Refuse a declaration/command keyword that is new relative to the original.

    Counting over the raw text (comments included) is deliberately strict: it
    cannot be bypassed by putting the command after a proof term or indenting
    it under a namespace, and a candidate that hides a declaration in a comment
    while adding a rewritten one still increases the count (review-634 finding
    5).  Only additions are refused; the line-level rules already cover the
    removal/reordering cases.
    """
    for word in _LEAN_KEYWORD_TOKENS:
        rx = _lean_keyword_pattern(word)
        allowed = len(rx.findall(original))
        found = len(rx.findall(candidate))
        if found > allowed:
            return {"rule": "code-added", "keyword": word}
    return None


def _lean_command_lines(stripped: str, decls: List[_LeanDecl]) -> List[str]:
    """Every top-level command line that is not itself a declaration.

    The preamble (before the first declaration) is frozen in full.  A
    theorem/lemma/example chunk's body is free proof, but a command line inside
    it is not: `end X`, `namespace X`, `include h` or `macro_rules …` after the
    `:=`/`by` is a new top-level command, not a tactic.
    """
    lines = stripped.splitlines()
    commands: List[str] = []
    first = decls[0].lineno if decls else len(lines)
    for line in lines[:first]:
        if line.strip():
            commands.append(_normalise(line))
    for decl in decls:
        if decl.kind not in _LEAN_THEOREM_KINDS:
            continue
        for line in lines[decl.lineno + 1 : decl.end]:
            if _lean_is_command_line(line):
                commands.append(_normalise(line))
    return commands


def _lean_command_violation(original: str, candidate: str) -> Optional[dict]:
    """Refuse an added or changed top-level command line.

    A multiset comparison lets unchanged commands be reordered but not added,
    removed or duplicated: adding `variable (h : False)` + `include h`, a
    shadowing `namespace`, a `local instance` or a `macro_rules` would otherwise
    change a frozen theorem's meaning while leaving its declaration text alone.
    """
    original_stripped = _lean_strip_comments(original)
    candidate_stripped = _lean_strip_comments(candidate)
    before = Counter(
        _lean_command_lines(original_stripped, _lean_parse(original_stripped))
    )
    after = Counter(
        _lean_command_lines(candidate_stripped, _lean_parse(candidate_stripped))
    )
    if before == after:
        return None
    for command, count in after.items():
        if count > before.get(command, 0):
            return {"rule": "code-added", "command": command}
    for command, count in before.items():
        if count > after.get(command, 0):
            return {"rule": "code-changed", "command": command, "removed": True}
    return {"rule": "code-changed"}


def _lean_decl_violation(original: str, candidate: str) -> Optional[dict]:
    """Compare declarations: frozen signatures, frozen code, helper lemmas ok."""
    original_decls = _lean_parse(_lean_strip_comments(original))
    candidate_decls = _lean_parse(_lean_strip_comments(candidate))
    used = [False] * len(candidate_decls)
    pairs: List[Tuple[_LeanDecl, _LeanDecl]] = []

    for original_decl in original_decls:
        match_index = None
        for index, candidate_decl in enumerate(candidate_decls):
            if used[index]:
                continue
            if (
                candidate_decl.kind == original_decl.kind
                and candidate_decl.name == original_decl.name
            ):
                match_index = index
                break
        if match_index is None:
            return {
                "rule": "decl-removed",
                "kind": original_decl.kind,
                "name": original_decl.name,
            }
        used[match_index] = True
        pairs.append((original_decl, candidate_decls[match_index]))

    for before, after in pairs:
        if before.kind in _LEAN_THEOREM_KINDS:
            if _normalise(before.signature) != _normalise(after.signature):
                return {
                    "rule": "spec-changed",
                    "kind": before.kind,
                    "name": before.name,
                    "detail": _normalise(after.signature),
                }
        elif _normalise(before.signature) != _normalise(
            after.signature
        ) or _normalise(before.body) != _normalise(after.body):
            return {"rule": "code-changed", "kind": before.kind, "name": before.name}

    for index, candidate_decl in enumerate(candidate_decls):
        if used[index]:
            continue
        if candidate_decl.kind not in ("theorem", "lemma"):
            return {
                "rule": "code-added",
                "kind": candidate_decl.kind,
                "name": candidate_decl.name,
            }

    violation = _lean_command_violation(original, candidate)
    if violation is not None:
        return violation
    return _lean_keyword_violation(original, candidate)


def _scan_comment_line(line: str, depth: int, *, nested: bool) -> Tuple[str, int]:
    """Strip comments from one line, carrying block-comment state in and out.

    ``depth`` is the block-comment nesting at the start of the line; the return
    is the visible code (comments replaced by spaces, string literals copied)
    and the nesting at the end of the line.  A block comment that opens on one
    line and closes on a later one is therefore removed on every line it covers
    — the per-line view that let code after a closing ``*/`` pass the
    allow-list is gone.

    ``nested`` is true for Rust (Verus block comments nest) and false for Dafny.
    Assuming non-nesting for Dafny is the conservative direction: it can only
    expose more text as code, never hide code inside a comment.
    """
    out: List[str] = []
    index = 0
    end = len(line)
    while index < end:
        char = line[index]
        if depth > 0:
            if nested and line.startswith("/*", index):
                depth += 1
                out.append("  ")
                index += 2
            elif line.startswith("*/", index):
                depth -= 1
                out.append("  ")
                index += 2
            else:
                out.append(" ")
                index += 1
            continue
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
            out.append(" " * (end - index))
            index = end
            continue
        if line.startswith("/*", index):
            depth = 1
            out.append("  ")
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out), depth


def _strip_comments_lines(text: str, *, nested: bool) -> List[str]:
    """The visible code of every line, tracking block comments across lines."""
    stripped: List[str] = []
    depth = 0
    for line in text.splitlines():
        code, depth = _scan_comment_line(line, depth, nested=nested)
        stripped.append(code)
    return stripped


def _annotation_allowed(
    adapter: Adapter, rx: "re.Pattern[str]", line: str, code: str
) -> bool:
    """Decide whether one added/removed line is a permitted annotation.

    Dafny and Verus: a line whose visible code is empty is a pure comment and
    is always allowed.  The decision is made on ``code`` — the line with
    comments removed using the multi-line comment state — never on the raw
    prefix: a line that *starts* with ``//`` but begins inside a block comment
    can close that comment and then carry code (review-634 finding 3).  A line
    with any ``"`` is never an annotation — that also catches every Rust raw
    string (``r"…"``, ``r#"…"#``), which the comment scanner cannot reliably
    parse — unless its visible code is empty.  With no string literal, the
    allow-list regex is matched against ``code``, so an annotation cannot carry
    code that a comment started on an earlier line.  SMT keeps its own
    quoted-string ``set-option``/``set-info`` allow-list.
    """
    if adapter.lang in ("dafny", "verus"):
        if not code.strip():
            return True
        if '"' in line:
            return False
        return bool(rx.search(code.rstrip()))
    return bool(rx.search(line.rstrip()))


def _annotation_violation(
    adapter: Adapter, original: str, candidate: str
) -> Optional[dict]:
    """Where code may not change, only allow-listed lines may be added/removed."""
    if not adapter.annotation_line_re:
        return None
    rx = _compile(adapter.annotation_line_re)
    original_lines = original.splitlines()
    candidate_lines = candidate.splitlines()
    if adapter.lang in ("dafny", "verus"):
        nested = adapter.lang == "verus"
        original_code = _strip_comments_lines(original, nested=nested)
        candidate_code = _strip_comments_lines(candidate, nested=nested)
    else:
        original_code = original_lines
        candidate_code = candidate_lines

    original_index = 0
    candidate_index = 0
    for entry in difflib.ndiff(original_lines, candidate_lines):
        tag = entry[:2]
        if tag == "? ":
            continue
        if tag == "  ":
            original_index += 1
            candidate_index += 1
            continue
        if tag == "- ":
            line = original_lines[original_index]
            code = original_code[original_index]
            original_index += 1
            change = "removed"
        elif tag == "+ ":
            line = candidate_lines[candidate_index]
            code = candidate_code[candidate_index]
            candidate_index += 1
            change = "added"
        else:
            continue
        if not _annotation_allowed(adapter, rx, line, code):
            return {"rule": "code-changed", "change": change, "line": line}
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

    if adapter.lang == "lean":
        # Lean code may not change: declarations are frozen (only proof bodies
        # and added helper lemmas are free).  This replaces the spec-line
        # regex; neither the spec nor the annotation rule applies to Lean.
        violation = _lean_decl_violation(original, candidate)
        if violation is not None:
            report["verdict"] = REFUTED
            report["violations"].append(violation)
            report["reason"] = (
                "spec changed"
                if violation["rule"] == "spec-changed"
                else "declaration changed outside the allow-list"
            )
            return report
    else:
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
