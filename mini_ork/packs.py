"""Plugin packs — manifest-driven bundles of recipes, verifiers and skills.

A pack is a directory (or a git repository) with a ``mini-ork-pack.yaml`` at its
root. Installing one copies its content into the places mini-ork already reads
(``<home>/recipes``, ``<home>/verifiers``, ``<home>/config/skills``), pins every
installed file by SHA-256 in ``<home>/plugins.lock.json`` and lets ``verify`` /
``remove`` work from that lock alone.

Design points that matter for safety:

* **Read, never run.** Review prints a pack's files and the first 40 lines of
  every verifier; risky commands are flagged with the *same* deny patterns the
  recipe builder already uses (imported, not copied). No pack code is executed
  during install or review.
* **Contained paths.** A manifest entry may not be absolute, may not contain a
  ``..`` segment and may not resolve (through a symlink) outside the pack root.
* **Atomic install with rollback.** Everything is staged under ``<home>`` first,
  then moved into place; each recipe is run through the existing
  ``mini_ork.cli.recipes.check_recipe`` and any error rolls the whole install
  back, restoring anything that was replaced.
* **Two tiers.** ``simple`` (a missing ``config/plugins.yaml``) is
  ``--yes``-friendly with warnings; ``secure`` refuses ``--yes``, requires a
  full commit SHA for git sources, enforces an optional index ``sha256``, and
  blocks risky code on every deny pattern plus compound patterns in markdown
  prose (a bare-word prose mention is an advisory note). Both fail closed.

Exit-code contract used by the CLI layer: ``0`` ok, ``1`` a blocked install /
drift / failed check, ``2`` usage or configuration error.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

try:  # POSIX only; a missing fcntl degrades to lock-free atomic writes
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

#: The manifest file at a pack's root.
MANIFEST_NAME = "mini-ork-pack.yaml"

#: The lock file, relative to a mini-ork home.
LOCK_NAME = "plugins.lock.json"

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_USAGE = 2

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
_TOP_KEYS = {"name", "version", "description", "provides"}
_PROVIDE_KEYS = {"recipes", "verifiers", "skills"}
_URL_RE = re.compile(r"^(?:https?://|ssh://|git://|file://|git@)")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# ─────────────────────────────────────────────────────────────────────────────
# errors
# ─────────────────────────────────────────────────────────────────────────────


class ConfigError(Exception):
    """A usage or configuration problem — the CLI maps this to exit 2."""


class ManifestError(ConfigError):
    """The pack manifest is missing, malformed or escapes the pack root."""


class SourceError(ConfigError):
    """The pack source could not be resolved or cloned."""


# ─────────────────────────────────────────────────────────────────────────────
# risk scanning (shared with the recipe builder — imported, never copied)
# ─────────────────────────────────────────────────────────────────────────────

from mini_ork.recipe_builder import (  # noqa: E402
    _DENY_PATTERNS,
    _WORD_PATTERN,
    _pattern_matches,
)


#: A network fetch word. A bare mention (``Read the curl docs``) is not enough;
#: the word must appear on the same line as an execution indicator below.
_FETCH_WORD_RE = re.compile(
    r"(?<![a-z0-9_])(?:curl|wget|fetch|invoke-webrequest|iwr)(?![a-z0-9_])"
)
#: An interpreter invocation: an optional ``sudo`` (with flags such as ``-E``,
#: or argument-taking flags such as ``-u root``) and ``env`` prefix (possibly
#: reached by path, ``/usr/bin/env``), an optional path (``/bin/bash``), then
#: the interpreter.
_INTERPRETER_RE = (
    r"(?:sudo(?:\s+(?:(?:-u|-g|-p|-C|-U)\s+\S+|-[^\s]+))*\s+)?"
    r"(?:(?:[\w.~/-]*/)?env(?:\s+(?:-[^\s]+|\w+=\S+))*\s+)?"
    r"(?:[\w.~/-]*/)?"
    r"(?:sh|bash|zsh|python3|python|perl|ruby|node)"
    r"(?![a-z0-9_])"
)
#: A pipe into an interpreter, optionally through ``sudo`` and/or ``env``.
_EXEC_PIPE_RE = re.compile(r"\|\s*" + _INTERPRETER_RE)
#: A non-pipe execution indicator: ``iex`` / ``Invoke-Expression``, ``eval``,
#: process substitution into ``source`` / ``.`` / a shell, or ``sh -c "$(…)``.
#: The ``-c`` form is intentionally unanchored: Homebrew's installer is
#: ``/bin/bash -c "$(curl …)"``, whose ``sh`` suffix must match, as must the
#: same shape under ``bash`` and ``zsh``.
_EXEC_OTHER_RE = re.compile(
    r"(?<![a-z0-9_])(?:iex|invoke-expression|eval)(?![a-z0-9_])"
    r"|(?<![a-z0-9_])(?:source|\.|sh|bash|zsh)\s*<\("
    r"|sh\s+-c\s+[\"']?\$\("
)
#: A ``>`` redirect that writes a file: not a file-descriptor redirect
#: (``2>/dev/null``, ``>&2``) and not a discard to ``/dev/null``, which writes
#: nothing an interpreter could later run.
_REDIRECT_TO_FILE = r"|(?<![<>&\-\d])>(?![>&])(?!\s*/dev/null(?![a-z0-9_/]))"
_REDIRECT_TO_FILE_RE = re.compile(_REDIRECT_TO_FILE[1:])
#: A fetch that writes the response to a file: ``-o`` / ``--output`` /
#: ``-OutFile`` (also bundled into a short-flag run such as ``curl -LO``,
#: ``curl -fsSLo`` or ``wget -qO``), or a ``>`` redirect that is not a
#: file-descriptor redirect (``2>/dev/null`` writes nowhere, so it must not
#: count). Required before a following ``&&``/``;`` interpreter counts as
#: download-and-execute, so a local script run such as
#: ``git fetch origin && bash build.sh`` is not flagged.
_FETCH_TO_FILE_RE = re.compile(
    r"(?:--output-document|--output|-outfile|-o)(?![a-z0-9_])"
    r"|(?:^|\s)-[A-Za-z0-9]*[oO](?![a-zA-Z0-9_])"
    + _REDIRECT_TO_FILE
)
#: ``wget`` writes the response to a file by default, so a bare
#: ``wget URL && bash install.sh`` is download-and-execute even without an
#: explicit ``-O``. The exception is the stdout form (``-O -`` / ``-qO -`` /
#: ``-qO-``), where nothing is written and the later interpreter runs an
#: unrelated local script.
_WGET_RE = re.compile(r"(?<![a-z0-9_])wget(?![a-z0-9_])")
#: Lower-case ``o`` because :func:`_download_and_execute` lower-cases the line
#: before matching, so wget's ``-O -`` arrives as ``-o -``.
#: Anchored to a whole flag token, so ``--no-check-certificate`` or a
#: hyphenated URL segment (``/my-repo-tools/``) is never read as ``-O -``.
_WGET_STDOUT_RE = re.compile(r"(?:^|\s)-[a-z]*o\s*-(?=\s|$)")
#: A ``&&`` or ``;`` followed by an interpreter or ``chmod +x``. Only counts
#: together with :data:`_FETCH_TO_FILE_RE` on the same line.
_EXEC_AFTER_SEP_RE = re.compile(
    r"(?:&&|;)\s*" + _INTERPRETER_RE
    + r"|(?:&&|;)\s*chmod\s+\+x(?![a-z0-9_])"
)


def _download_and_execute(text: str) -> list[dict]:
    """A ``download-and-execute`` hit when one line fetches *and* executes.

    The rule is deliberately per-line: a fetch word (``curl``, ``wget``,
    ``fetch``, ``Invoke-WebRequest``, ``iwr``) and an execution indicator must
    share a line, so prose that merely mentions both concepts on different
    lines — or a benign sentence such as ``Use curl to check the endpoint
    returns 200.`` — is not flagged. Matching is case-insensitive with
    whitespace normalized. The shared deny list is unchanged; this detector
    lives here.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    for line in text.splitlines():
        normalised = " ".join(line.lower().split())
        if not normalised:
            continue
        if not _FETCH_WORD_RE.search(normalised):
            continue
        if _EXEC_PIPE_RE.search(normalised) or _EXEC_OTHER_RE.search(
            normalised
        ):
            return [{"pattern": "download-and-execute"}]
        # A ``&&``/``;`` interpreter only counts when the fetch wrote a file;
        # otherwise it runs some local script unrelated to the download.
        if _fetch_writes_file(normalised) and _EXEC_AFTER_SEP_RE.search(
            normalised
        ):
            return [{"pattern": "download-and-execute"}]
    return []


def _fetch_writes_file(line: str) -> bool:
    """True when the fetch on ``line`` saves the response to a file.

    ``wget`` saves to a file unless told to stream to stdout (``-O -``), so a
    bare ``wget URL && bash script`` counts even with no ``-O`` flag. Any other
    fetch needs an explicit output flag (including one bundled into a
    short-flag run, ``curl -fsSLo file``) or a ``>`` redirect that is not a
    file-descriptor redirect (``2>/dev/null``).
    """
    if _WGET_RE.search(line):
        # Streaming to stdout writes no file, unless that stdout is then
        # redirected into one (``wget -qO- URL > x.sh && bash x.sh``).
        if _WGET_STDOUT_RE.search(line):
            return bool(_REDIRECT_TO_FILE_RE.search(line))
        return True
    return bool(_FETCH_TO_FILE_RE.search(line))


def scan_text_for_risky(text: str) -> list[dict]:
    """Return one ``{"pattern": ...}`` per risky command present in ``text``.

    Reuses :data:`mini_ork.recipe_builder._DENY_PATTERNS` and its matcher so a
    command flagged here is flagged by ``risky_checks`` and vice versa. The deny
    list is imported, not duplicated. The per-line ``download-and-execute``
    detector is added on top, because no single deny pattern expresses "a fetch
    and an execution on one line".
    """
    if not isinstance(text, str) or not text.strip():
        return []
    hits: list[dict] = []
    for pattern in _DENY_PATTERNS:
        if _pattern_matches(text, pattern):
            hits.append({"pattern": pattern})
    hits.extend(_download_and_execute(text))
    return hits


# Markdown *code* — fenced blocks (any language), indented blocks, and inline
# spans. In the simple tier prose is deliberately excluded: a prompt that says
# "never run `rm -rf /`" documents a pattern instead of executing it, so it is
# an advisory note, not a warning. The secure tier blocks prose too, but only
# on a compound command pattern (`rm -rf /`, `| sh`, …); a bare-word mention
# such as sudo or ssh stays advisory, while a pipeline that installs from the
# network must not go through unattended.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
#: A fence run after arbitrary leading whitespace. Used only inside a list
#: continuation, where the indentation is measured in columns, not characters.
_INDENTED_FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})")
#: A leading blockquote marker chain (`>`, `>>`, `> >`, …). Stripped before the
#: line is classified, so a fence or an indented block inside a quote is code.
_BLOCKQUOTE_RE = re.compile(r"^(?: {0,3}> ?)+")

#: The indentation unit, in columns. A tab advances to the next stop.
_INDENT_WIDTH = 4


def _indent_width(line: str) -> int:
    """Leading indentation in columns; a tab advances to the next 4-column stop.

    CommonMark measures indentation in columns, not characters, so ``"\\t"``
    and ``"    "`` are both four columns and a mix such as ``"  \\t"`` reaches
    the same stop. Fence detection and indented-code detection must agree on
    this width, or the same line is a fence under one rule and prose under the
    other.
    """
    width = 0
    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += _INDENT_WIDTH - (width % _INDENT_WIDTH)
        else:
            break
    return width


def _is_indented(line: str) -> bool:
    """``True`` when ``line`` starts with at least four columns of whitespace."""
    return _indent_width(line) >= _INDENT_WIDTH


def _indented_fence(line: str):
    """The fence match for a fence indented four or more columns, else ``None``."""
    match = _INDENTED_FENCE_RE.match(line)
    if match is None or _indent_width(match.group(1)) < _INDENT_WIDTH:
        return None
    return match


def _is_fence_closing(line: str, char: str, length: int, indent: int) -> bool:
    """Whether ``line`` closes a fence opened at column ``indent``.

    A closing fence may carry the same leading whitespace as its opener, so a
    tab-indented list fence closes on a tab-indented line as well as on a
    space-indented one. Indentation beyond the opener's column is not a close.
    """
    if _indent_width(line) > max(3, indent):
        return False
    stripped = line.lstrip(" \t")
    return (
        re.match(rf"^{re.escape(char)}{{{length},}}\s*$", stripped) is not None
    )


def _strip_blockquote(line: str) -> str:
    """Remove one leading chain of ``>`` markers, keeping the quoted content."""
    return _BLOCKQUOTE_RE.sub("", line, count=1)


def _find_closing_ticks(line: str, start: int, ticks: int) -> int | None:
    """Index of the next backtick run of exactly ``ticks`` at/after ``start``."""
    i = start
    n = len(line)
    while i < n:
        if line[i] != "`":
            i += 1
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        if j - i == ticks:
            return i
        i = j
    return None


def _split_inline_code(line: str) -> tuple[list[str], str]:
    """Split a prose line into ``(inline_code_spans, prose_remainder)``."""
    spans: list[str] = []
    remainder: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            remainder.append(line[i])
            i += 1
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        ticks = j - i
        close = _find_closing_ticks(line, j, ticks)
        if close is None:
            remainder.append(line[i:j])
            i = j
            continue
        spans.append(line[j:close])
        i = close + ticks
    return spans, "".join(remainder)


def _markdown_code_and_prose(
    text: str,
) -> tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]:
    """``(code, prose)`` entries as ``(line, fragment, displayed line)``.

    ``fragment`` is the text matched against the deny patterns (an inline span,
    or a fenced/indented line). ``displayed`` is the original line, so a review
    can print ``file:line: <the line>`` even when only part of it was code.

    Fences are tracked by their marker character and run length so a shorter
    run inside a longer fence does not close it early. Inline spans are pulled
    out of prose, so a pattern is reported once, as code, not also as prose.

    Blockquote markers are stripped before a line is classified, so a fence or
    an indented block inside a quote is code. Inside a fence that was *not*
    opened in a quote they are literal content, so a ``> ``` `` line cannot
    close an ordinary code block early. An indented block directly after a
    closing fence is code too: the fence already ended the paragraph, so no
    blank line is needed. Otherwise an indented block counts as code only when
    it starts after a blank line and is not a list continuation — a nested list
    item or a wrapped paragraph indented by four spaces is prose. A fenced block
    indented four or more spaces inside a list continuation is a fence, not
    prose: CommonMark measures that indentation against the list item's content,
    so ``1. Connect:`` followed by a four-space-indented fence is code.
    """
    code: list[tuple[int, str, str]] = []
    prose: list[tuple[int, str, str]] = []
    fence: tuple[str, int, bool, int] | None = None
    in_list = False
    indented_code = False
    previous_blank = True  # a document may open with an indented code block
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if fence is not None:
            char, length, quoted, indent = fence
            # Blockquote markers are literal inside a fence opened outside a
            # quote, so ``> ``` `` is code, not a fence close.
            line = _strip_blockquote(raw) if quoted else raw
            if _is_fence_closing(line, char, length, indent):
                fence = None
                # A closing fence ends the paragraph, so an indented block may
                # follow it directly (no separating blank line required).
                previous_blank = True
            else:
                code.append((lineno, line, raw))
                previous_blank = False
            continue
        line = _strip_blockquote(raw)
        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            run = opening.group(1)
            fence = (
                run[0],
                len(run),
                bool(_BLOCKQUOTE_RE.match(raw)),
                _indent_width(line[: opening.start(1)]),
            )
            previous_blank = False
            continue
        blank = not line.strip()
        if indented_code:
            if blank or _is_indented(line):
                if not blank:
                    code.append((lineno, line, raw))
                previous_blank = blank
                continue
            indented_code = False
        if blank:
            previous_blank = True
            continue
        indented = _is_indented(line)
        if _LIST_ITEM_RE.match(line):
            in_list = True
        elif not indented:
            in_list = False
        if in_list and indented:
            nested = _indented_fence(line)
            if nested:
                run = nested.group(2)
                fence = (
                    run[0],
                    len(run),
                    bool(_BLOCKQUOTE_RE.match(raw)),
                    _indent_width(nested.group(1)),
                )
                previous_blank = False
                continue
        if indented and previous_blank and not in_list:
            indented_code = True
            code.append((lineno, line, raw))
            previous_blank = False
            continue
        spans, remainder = _split_inline_code(line)
        for span in spans:
            code.append((lineno, span, raw))
        if remainder.strip():
            prose.append((lineno, remainder, raw))
        previous_blank = False
    return code, prose


def scan_markdown_for_risky(
    text: str,
) -> tuple[list[dict], list[tuple[int, str]]]:
    """``(code_hits, prose_mentions)`` for a markdown document.

    ``code_hits`` are risky-command hits inside code (the blocking surface).
    ``prose_mentions`` are ``(line, pattern)`` pairs found in prose: advisory
    notes in the simple tier, and in the secure tier blocking only when the
    pattern is a compound command rather than a single word.
    """
    code, prose = _markdown_code_and_prose(text)
    code_hits = scan_text_for_risky(
        "\n".join(fragment for _lineno, fragment, _display in code)
    )
    mentions: list[tuple[int, str]] = []
    for lineno, segment, _display in prose:
        for hit in scan_text_for_risky(segment):
            mentions.append((lineno, hit["pattern"]))
    return code_hits, mentions


def _markdown_hits(text: str, tier: str) -> tuple[list[dict], list[dict]]:
    """Per-line ``{"pattern", "line", "text"}`` code and prose hits.

    Each fragment is matched on its own so the review can name the line, then a
    whole-text pass adds any pattern the fragments missed. A code phrase split
    across fenced lines is caught in both tiers; in the secure tier the raw
    file is scanned as one string too, so a phrase split by a soft line break
    (``rm -rf`` / ``/``, ``chmod`` / ``777``) still blocks. A missed pattern is
    kept with no line, because no single line contains it.
    """
    code, prose = _markdown_code_and_prose(text)
    code_hits = _fragment_hits(code)
    prose_hits = _fragment_hits(prose)

    matched = {hit["pattern"] for hit in code_hits}
    joined_code = "\n".join(fragment for _lineno, fragment, _display in code)
    for hit in scan_text_for_risky(joined_code):
        if hit["pattern"] not in matched:
            matched.add(hit["pattern"])
            code_hits.append({"pattern": hit["pattern"], "line": None, "text": ""})

    if tier == "secure":
        matched |= {hit["pattern"] for hit in prose_hits}
        for hit in scan_text_for_risky(text):
            if hit["pattern"] not in matched:
                matched.add(hit["pattern"])
                prose_hits.append(
                    {
                        "pattern": hit["pattern"],
                        "line": None,
                        "text": "",
                        "prose": True,
                    }
                )
    return code_hits, prose_hits


def _fragment_hits(fragments: Iterable[tuple[int, str, str]]) -> list[dict]:
    """Risky hits in ``(line, fragment, displayed)`` entries, one per pattern."""
    hits: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for lineno, fragment, display in fragments:
        for hit in scan_text_for_risky(fragment):
            key = (lineno, hit["pattern"])
            if key in seen:
                continue
            seen.add(key)
            hits.append(
                {"pattern": hit["pattern"], "line": lineno, "text": display}
            )
    return hits


def _text_hits(text: str) -> list[dict]:
    """Per-line risky hits for a script, verifier or whole-file markdown scan.

    Each line is matched on its own so the review can name it, then any pattern
    the whole-text scan finds that no single line did is kept (with no line) so
    blocking semantics never regress.
    """
    hits: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        for hit in scan_text_for_risky(line):
            key = (lineno, hit["pattern"])
            if key in seen:
                continue
            seen.add(key)
            hits.append({"pattern": hit["pattern"], "line": lineno, "text": line})
    matched = {hit["pattern"] for hit in hits}
    for hit in scan_text_for_risky(text):
        if hit["pattern"] not in matched:
            hits.append({"pattern": hit["pattern"], "line": None, "text": ""})
    return hits


# ─────────────────────────────────────────────────────────────────────────────
# small filesystem helpers
# ─────────────────────────────────────────────────────────────────────────────


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _iter_files(root: Path) -> Iterable[Path]:
    for p in sorted(root.rglob("*")):
        if p.is_file():
            yield p


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_yaml(path: Path):
    import yaml

    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}, None
    except Exception as exc:  # a parse failure is a finding, not a default
        return None, f"{type(exc).__name__}: {exc}"


# ─────────────────────────────────────────────────────────────────────────────
# manifest
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Manifest:
    """A validated pack manifest, with entries resolved inside the root."""

    root: Path
    name: str
    version: str
    description: str
    recipes: list[Path] = field(default_factory=list)
    verifiers: list[Path] = field(default_factory=list)
    skills: list[Path] = field(default_factory=list)
    #: Every file the pack provides, lexically relative to ``root``.
    files: list[Path] = field(default_factory=list)


def _symlink_error(path: Path, root: Path) -> ManifestError:
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = str(path)
    return ManifestError(f"{rel} is a symlink; packs may not contain symlinks")


def _safe_rel(entry: str, root: Path) -> Path:
    """Resolve a manifest path, refusing escapes before touching the filesystem."""
    if not isinstance(entry, str) or not entry.strip():
        raise ManifestError("manifest path entries must be non-empty strings")
    raw = Path(entry)
    if raw.is_absolute():
        raise ManifestError(f"manifest path {entry!r} must be relative, not absolute")
    if ".." in raw.parts:
        raise ManifestError(f"manifest path {entry!r} must not contain a '..' segment")
    target = root / raw
    # Refuse a symlink anywhere on the path, not just the last component:
    # resolving would follow the link and hide the fact that it was one. Every
    # prefix is checked before descending, so an ancestor link such as
    # ``recipes -> real`` is refused even though it points inside the pack.
    probe = root
    for part in raw.parts:
        probe = probe / part
        if probe.is_symlink():
            rel = probe.relative_to(root).as_posix()
            raise ManifestError(f"{rel} is a symlink; packs may not contain symlinks")
    try:
        resolved = target.resolve(strict=True)
    except OSError as exc:
        raise ManifestError(f"manifest path {entry!r} does not exist") from exc
    if not _within(resolved, root):
        raise ManifestError(f"manifest path {entry!r} resolves outside the pack")
    return resolved


def _walk_entry(entry: Path, root: Path) -> list[Path]:
    """Every regular file under one entry; any symlink refuses the pack.

    Walks with ``followlinks=False`` and checks the entry, each directory and
    each file explicitly, so a link is refused whether it points inside or
    outside the pack. The install copy step copies exactly this list.
    """
    if entry.is_symlink():
        raise _symlink_error(entry, root)
    if entry.is_file():
        return [entry]
    if not entry.is_dir():
        raise ManifestError(
            f"{entry.relative_to(root).as_posix()} is neither a regular file "
            "nor a directory"
        )
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            child = base / name
            if child.is_symlink():
                raise _symlink_error(child, root)
        for name in filenames:
            child = base / name
            if child.is_symlink():
                raise _symlink_error(child, root)
            # Only regular files are installable content. FIFOs, sockets and
            # device nodes were filtered out by the pre-hardening
            # ``rglob`` + ``is_file()`` walk; keep that filter so a named pipe
            # can neither crash the copy nor make the risky scan block on a
            # read that never returns.
            if not child.is_file():
                continue
            files.append(child)
    return sorted(files)


def load_manifest(pack_root: Path) -> Manifest:
    """Parse and validate ``<pack_root>/mini-ork-pack.yaml``."""
    root = Path(pack_root).resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ManifestError(f"{manifest_path} not found")
    data, err = _safe_yaml(manifest_path)
    if err is not None:
        raise ManifestError(f"{MANIFEST_NAME}: {err}")
    if not isinstance(data, dict):
        raise ManifestError(f"{MANIFEST_NAME}: expected a mapping at the top level")

    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ManifestError(
            f"{MANIFEST_NAME}: unknown key(s) {sorted(unknown)}; "
            f"allowed: {sorted(_TOP_KEYS)}"
        )

    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ManifestError(
            f"{MANIFEST_NAME}: `name` must match ^[a-z][a-z0-9-]{{1,47}}$, got {name!r}"
        )
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ManifestError(f"{MANIFEST_NAME}: `version` must be a non-empty string")
    description = data.get("description", "")
    if not isinstance(description, str):
        raise ManifestError(f"{MANIFEST_NAME}: `description` must be a string")

    provides = data.get("provides", {})
    if not isinstance(provides, dict):
        raise ManifestError(f"{MANIFEST_NAME}: `provides` must be a mapping")
    unknown = set(provides) - _PROVIDE_KEYS
    if unknown:
        raise ManifestError(
            f"{MANIFEST_NAME}: unknown `provides` key(s) {sorted(unknown)}; "
            f"allowed: {sorted(_PROVIDE_KEYS)}"
        )

    manifest = Manifest(
        root=root, name=name, version=version, description=description
    )

    def _paths(kind: str) -> list[Path]:
        entries = provides.get(kind, [])
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ManifestError(f"{MANIFEST_NAME}: `provides.{kind}` must be a list")
        out: list[Path] = []
        for entry in entries:
            out.append(_safe_rel(entry, root))
        return out

    manifest.recipes = _paths("recipes")
    manifest.verifiers = _paths("verifiers")
    manifest.skills = _paths("skills")

    for recipe in manifest.recipes:
        if not recipe.is_dir() or not (recipe / "workflow.yaml").is_file():
            raise ManifestError(
                f"recipe {recipe.relative_to(root)} must be a directory with workflow.yaml"
            )
    for skill in manifest.skills:
        if not skill.is_dir() or not (skill / "SKILL.md").is_file():
            raise ManifestError(
                f"skill {skill.relative_to(root)} must be a directory with SKILL.md"
            )
    for verifier in manifest.verifiers:
        if not verifier.is_file():
            raise ManifestError(
                f"verifier {verifier.relative_to(root)} must be a file"
            )

    seen_files: set[Path] = set()
    for entry in (*manifest.recipes, *manifest.verifiers, *manifest.skills):
        for path in _walk_entry(entry, root):
            seen_files.add(path)
    manifest.files = sorted(seen_files)
    return manifest


def canonical_digest(manifest: Manifest) -> str:
    """SHA-256 over sorted ``<path>\\0<sha256>\\n`` lines.

    The path is POSIX-relative to the pack root; the file hash is over the
    file's bytes. ``config/plugin-index.example.yaml`` documents the same
    formula, so an index author can reproduce it.
    """
    entries: list[tuple[str, str]] = []
    for path in manifest.files:
        rel = path.relative_to(manifest.root).as_posix()
        entries.append((rel, _sha256_file(path)))
    entries.sort()
    h = hashlib.sha256()
    for rel, digest in entries:
        h.update(f"{rel}\0{digest}\n".encode("utf-8"))
    return h.hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# publishing: assemble a pack from content already in the home
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class PackBuild:
    """A freshly written pack: its root, validated manifest and digest."""

    root: Path
    manifest: Manifest
    digest: str
    #: ``(pack-relative path, pattern)`` for every risky-command hit, so the
    #: publisher can show what a secure-tier installer would block.
    risky: list[tuple[str, str]] = field(default_factory=list)


def _check_item_name(value: str, kind: str) -> None:
    """Refuse an item name that is not one path component under the home."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"--{kind} must be a non-empty name")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ConfigError(f"--{kind} {value!r} must be a single name, not a path")
    if Path(value).is_absolute():
        raise ConfigError(f"--{kind} {value!r} must be a single name, not a path")


def create_pack(
    out_dir,
    *,
    name: str,
    version: str,
    description: str = "",
    home: Path,
    recipe_ids: Iterable[str] = (),
    skill_names: Iterable[str] = (),
    verifier_paths: Iterable[str] = (),
) -> PackBuild:
    """Assemble a pack into ``out_dir`` from content already in ``home``.

    Recipes come from ``<home>/recipes/<id>``, skills from
    ``<home>/config/skills/<name>`` and verifiers from the paths given. The
    refused cases — an invalid ``--name``, a non-empty ``OUT_DIR``, an unknown
    item, or a symlink anywhere in an item — all raise :class:`ConfigError`
    before the manifest is written, so a refused run leaves no manifest behind.
    """
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(
            f"--name must match ^[a-z][a-z0-9-]{{1,47}}$, got {name!r}"
        )
    if not isinstance(version, str) or not version.strip():
        raise ConfigError("--version must be a non-empty string")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise ConfigError("--description must be a string")

    out = Path(out_dir)
    if out.exists():
        if not out.is_dir():
            raise ConfigError(f"OUT_DIR {out} exists and is not a directory")
        if any(out.iterdir()):
            raise ConfigError(f"OUT_DIR {out} is not empty; refusing to overwrite")

    home = Path(home)
    items: list[tuple[str, Path, str]] = []  # (dest_rel, src, kind)

    for recipe_id in recipe_ids:
        _check_item_name(recipe_id, "recipe")
        src = home / "recipes" / recipe_id
        if not src.is_dir() or not (src / "workflow.yaml").is_file():
            raise ConfigError(
                f"unknown recipe {recipe_id!r}: no {src} with workflow.yaml"
            )
        items.append((f"recipes/{recipe_id}", src, "recipe"))

    for skill_name in skill_names:
        _check_item_name(skill_name, "skill")
        src = home / "config" / "skills" / skill_name
        if not src.is_dir() or not (src / "SKILL.md").is_file():
            raise ConfigError(
                f"unknown skill {skill_name!r}: no {src} with SKILL.md"
            )
        items.append((f"skills/{skill_name}", src, "skill"))

    for verifier in verifier_paths:
        src = Path(verifier).expanduser()
        if not src.is_file():
            raise ConfigError(f"unknown verifier {verifier!r}: no such file")
        items.append((f"verifiers/{src.name}", src, "verifier"))

    dest_seen: dict[str, Path] = {}
    for dest_rel, src, _kind in items:
        if dest_rel in dest_seen:
            raise ConfigError(
                f"two items would both be written to {dest_rel}"
            )
        dest_seen[dest_rel] = src

    # Resolve every file and refuse a symlink anywhere in an item *before*
    # writing anything, so a refused pack leaves no manifest and no partial tree.
    plan: list[tuple[str, Path]] = []
    for dest_rel, src, _kind in items:
        if src.is_symlink():
            raise ManifestError(
                f"{src.name} is a symlink; packs may not contain symlinks"
            )
        if src.is_dir():
            for path in _walk_entry(src, src):
                rel = path.relative_to(src).as_posix()
                plan.append((f"{dest_rel}/{rel}", path))
        else:
            plan.append((dest_rel, src))

    out.mkdir(parents=True, exist_ok=True)
    copied: list[tuple[str, Path]] = []
    for dest_rel, src in plan:
        dest = out / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        copied.append((dest_rel, dest))

    manifest_data: dict = {"name": name, "version": version}
    if description:
        manifest_data["description"] = description
    manifest_data["provides"] = {
        "recipes": [dest for dest, _src, kind in items if kind == "recipe"],
        "verifiers": [
            dest for dest, _src, kind in items if kind == "verifier"
        ],
        "skills": [dest for dest, _src, kind in items if kind == "skill"],
    }
    import yaml  # noqa: PLC0415

    (out / MANIFEST_NAME).write_text(
        yaml.safe_dump(manifest_data, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )

    manifest = load_manifest(out)
    digest = canonical_digest(manifest)

    risky: list[tuple[str, str]] = []
    for dest_rel, path in copied:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for hit in scan_text_for_risky(text):
            risky.append((dest_rel, hit["pattern"]))
    return PackBuild(root=out.resolve(), manifest=manifest, digest=digest, risky=risky)


# ─────────────────────────────────────────────────────────────────────────────
# configuration
# ─────────────────────────────────────────────────────────────────────────────


def load_tier(home: Path) -> str:
    """Read ``<home>/config/plugins.yaml``'s ``tier``; missing means simple."""
    path = Path(home) / "config" / "plugins.yaml"
    if not path.is_file():
        return "simple"
    data, err = _safe_yaml(path)
    if err is not None:
        raise ConfigError(f"invalid config/plugins.yaml: {err}")
    if not isinstance(data, dict):
        raise ConfigError("config/plugins.yaml: expected a mapping")
    tier = data.get("tier", "simple")
    if tier not in ("simple", "secure"):
        raise ConfigError(
            "config/plugins.yaml: tier must be 'simple' or 'secure', "
            f"got {tier!r}"
        )
    return tier


def _normalise_sha(value) -> str | None:
    """A digest as a lowercase hex string, or ``None`` when absent.

    PyYAML parses an unquoted all-digit digest as an ``int`` (an all-zero
    ``sha256:`` becomes ``0``). Rendering it back as zero-padded hex keeps the
    check armed instead of silently disabling it; a real digest is never
    actually an integer.
    """
    if isinstance(value, str):
        return value.strip().lower() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return format(value, "064x")
    return None


def lookup_index(home: Path, name: str) -> dict:
    """The merged index entry for ``name``.

    The merged view is the local ``plugin-index.yaml`` first, then every remote
    index declared in ``plugins.yaml`` in order, first definition winning. This
    is the one lookup path, so ``install <name>`` resolves a name that only a
    remote index defines. A configuration problem (bad entry, missing pin,
    duplicate in the secure tier) raises :class:`ConfigError`.
    """
    from mini_ork.plugin_index import load_merged_index  # noqa: PLC0415

    view = load_merged_index(Path(home))
    merged = view.entries.get(name)
    if merged is None:
        if name in view.errors:
            raise ConfigError(view.errors[name])
        if not view.sources:
            path = Path(home) / "config" / "plugin-index.yaml"
            raise ConfigError(
                f"no plugin index at {path}; install by path or git URL instead"
            )
        raise ConfigError(f"plugin index: no entry for {name!r}")
    entry = merged.entry
    if not isinstance(entry.get("git"), str) or not entry["git"].strip():
        raise ConfigError(f"plugin index: {name!r} has no `git`")
    return entry


# ─────────────────────────────────────────────────────────────────────────────
# lock file
# ─────────────────────────────────────────────────────────────────────────────


def lock_path(home: Path) -> Path:
    return Path(home) / LOCK_NAME


def lock_sidecar(home: Path) -> Path:
    """The advisory lock file guarding the lock's read-modify-write."""
    return Path(home) / (LOCK_NAME + ".lock")


@contextlib.contextmanager
def _lock_plugins(home: Path):
    """Exclusive ``flock`` over the whole lock read-modify-write.

    Held from reading ``plugins.lock.json`` until the atomic write completes,
    so two installs (or an install and a remove) serialize instead of losing
    one entry. On a platform without ``fcntl`` the critical section still runs
    and the write stays atomic — only the cross-process mutex is unavailable.
    """
    if fcntl is None:
        yield
        return
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_sidecar(home), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_lock(home: Path) -> dict:
    path = lock_path(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a JSON object")
    return data


def write_lock(home: Path, data: dict) -> None:
    """Write the lock atomically with mode 0600."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    path = lock_path(home)
    fd, tmp_name = tempfile.mkstemp(prefix=".plugins.lock.", dir=str(home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


# ─────────────────────────────────────────────────────────────────────────────
# sources
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ResolvedSource:
    root: Path
    display: str
    commit: str | None
    kind: str  # "local" | "git"


def _is_url(value: str) -> bool:
    return bool(_URL_RE.match(value))


def _validate_subdir(path: str) -> str:
    """Normalise a ``path`` inside a git source, or raise ``ConfigError``.

    One repository may publish many packs (``packs/<name>/``); ``--path`` or an
    index entry's ``path`` names the directory that holds the manifest. It is
    relative, contains no ``..`` segment and is returned with ``.`` segments
    and duplicate slashes removed, so the lock records one spelling.
    """
    text = str(path).strip().replace("\\", "/")
    if not text:
        raise ConfigError("path: must not be empty")
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        raise ConfigError(f"path: {text!r} is absolute; a pack path is relative to the source")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts:
        raise ConfigError("path: must name a directory inside the source")
    if ".." in parts:
        raise ConfigError(f"path: {text!r} contains a `..` segment")
    return "/".join(parts)


def _source_kind(arg: str) -> str:
    """Classify an install argument: ``git`` / ``local`` / ``index`` / ``missing``.

    ``install`` expands ``~`` once before calling this, so ``arg`` is already a
    real filesystem path when one is intended; expanding here too would be a
    second (no-op, but redundant) expansion.
    """
    if _is_url(arg):
        return "git"
    path = Path(arg)
    if path.exists():
        if path.is_dir() and (path / MANIFEST_NAME).is_file():
            return "local"
        return "git"  # a bare repo, or a checkout without a manifest at its root
    if arg.startswith(("/", "./", "../", "~")):
        return "missing"
    return "index"


def _git_subcommand(args: list[str]) -> str:
    """The git subcommand named by ``args``, skipping pre-subcommand options.

    A post-clone call starts ``["-C", dest, "checkout", ...]``; reporting
    ``args[0]`` there would name the global option, not the subcommand.
    """
    takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in takes_value:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return ""


def _run_git(args: list[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, env=env, timeout=120
        )
    except FileNotFoundError as exc:
        # Git is absent: a SourceError keeps this a clean exit-2, never a
        # traceback out of the CLI.
        raise SourceError("git is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SourceError(
            f"git {_git_subcommand(args)} timed out after 120s"
        ) from exc


def _clone(url: str, ref: str | None, dest: Path) -> str:
    proc = _run_git(["clone", "--quiet", "--depth", "1", url, str(dest)])
    if proc.returncode != 0:
        raise SourceError(
            f"git clone failed for {url}: {proc.stderr.strip()[-500:]}"
        )
    if ref:
        co = _run_git(["-C", str(dest), "checkout", "--quiet", "--detach", ref])
        if co.returncode != 0:
            fetch = _run_git(
                ["-C", str(dest), "fetch", "--quiet", "--depth", "1", "origin", ref]
            )
            if fetch.returncode != 0:
                raise SourceError(
                    f"git fetch {ref} failed: {fetch.stderr.strip()[-500:]}"
                )
            co2 = _run_git(
                ["-C", str(dest), "checkout", "--quiet", "--detach", "FETCH_HEAD"]
            )
            if co2.returncode != 0:
                raise SourceError(
                    f"git checkout {ref} failed: {co2.stderr.strip()[-500:]}"
                )
    rev = _run_git(["-C", str(dest), "rev-parse", "HEAD"])
    if rev.returncode != 0:
        raise SourceError(f"git rev-parse failed: {rev.stderr.strip()[-500:]}")
    return rev.stdout.strip()


# ─────────────────────────────────────────────────────────────────────────────
# install targets
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Target:
    kind: str  # "recipe" | "verifier" | "skill"
    rel: str  # installed path relative to home, POSIX
    src: Path
    is_dir: bool
    name: str


def _targets(manifest: Manifest) -> list[Target]:
    targets: list[Target] = []
    seen: dict[str, Path] = {}

    def add(t: Target) -> None:
        prior = seen.get(t.rel)
        if prior is not None:
            if prior != t.src:
                raise ManifestError(
                    f"two provided entries both install to {t.rel}"
                )
            return
        seen[t.rel] = t.src
        targets.append(t)

    for recipe in manifest.recipes:
        add(Target("recipe", f"recipes/{recipe.name}", recipe, True, recipe.name))
    for verifier in manifest.verifiers:
        add(
            Target(
                "verifier", f"verifiers/{verifier.name}", verifier, False,
                verifier.name,
            )
        )
    for skill in manifest.skills:
        add(
            Target(
                "skill", f"config/skills/{skill.name}", skill, True, skill.name
            )
        )
    return targets


def _copy_plan(
    manifest: Manifest, targets: Iterable[Target]
) -> list[tuple[str, Path]]:
    """``(dest_rel, src)`` for every validated file — the only copy surface.

    Built from :attr:`Manifest.files`, which the validator walked with symlinks
    refused, so a link can never reach the copy step. Directory targets copy
    their files one by one; no tree is copied.
    """
    plan: dict[str, Path] = {}
    for target in targets:
        if target.is_dir:
            for path in manifest.files:
                if _within(path, target.src):
                    rel = path.relative_to(target.src).as_posix()
                    plan[f"{target.rel}/{rel}"] = path
        else:
            plan[target.rel] = target.src
    return sorted(plan.items())


def _engine_recipe_ids() -> set[str]:
    """Recipe ids the engine ships, used for the shadow guard."""
    from mini_ork.recipes_catalog import list_recipes

    try:
        return {entry.id for entry in list_recipes(None)}
    except Exception as exc:  # catalog discovery is best-effort by design
        sys.stderr.write(f"warning: could not list engine recipes: {exc}\n")
        return set()


def _target_owned(rel: str, owned_files: Iterable[str]) -> bool:
    prefix = rel + "/"
    for owned in owned_files:
        if owned == rel or owned.startswith(prefix):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# review
# ─────────────────────────────────────────────────────────────────────────────


def _recipe_verifier_refs(recipe: Path, root: Path) -> tuple[list[str], list[Path]]:
    """The ``verifier_ref`` strings of a recipe and the files they resolve to."""
    refs: list[str] = []
    files: list[Path] = []
    data, err = _safe_yaml(recipe / "workflow.yaml")
    if err is not None or not isinstance(data, dict):
        return refs, files
    for node in data.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        ref = node.get("verifier_ref")
        if not isinstance(ref, str) or not ref:
            continue
        refs.append(ref)
        candidate = (recipe / ref)
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if resolved.is_file() and _within(resolved, root):
            files.append(resolved)
    return refs, files


def _verifier_display_map(manifest: Manifest) -> list[tuple[Path, str]]:
    seen: dict[Path, str] = {}
    for verifier in manifest.verifiers:
        seen[verifier] = verifier.relative_to(manifest.root).as_posix()
    for recipe in manifest.recipes:
        _refs, files = _recipe_verifier_refs(recipe, manifest.root)
        for path in files:
            seen.setdefault(path, path.relative_to(manifest.root).as_posix())
    return sorted(seen.items(), key=lambda item: item[1])


#: Recipe files scanned for risky commands besides verifiers.
_SCRIPT_SUFFIXES = (".py", ".sh", ".bash")


def _has_exec_bit(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & 0o111)
    except OSError:
        return False


def _recipe_spec_checks(data) -> list[str]:
    """The ``check:`` strings of a parsed recipe spec.

    ``recipe.spec.json`` stores each step's command under ``steps[].check``
    (see ``mini_ork.recipe_author.SPEC_SCHEMA``), which is where the renderer
    emits it. A top-level ``checks`` array (older drafts or a hand-written
    spec) is tolerated as well, so no spelling of a check command escapes the
    scan.
    """
    checks: list[str] = []

    def add(value) -> None:
        if isinstance(value, str) and value.strip():
            checks.append(value)

    if not isinstance(data, dict):
        return checks
    steps = data.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                add(step.get("check"))
    extra = data.get("checks")
    if isinstance(extra, list):
        for item in extra:
            if isinstance(item, dict):
                add(item.get("check"))
            else:
                add(item)
    return checks


def _recipe_spec_check_hits(path: Path) -> list[dict]:
    """Risky hits among the ``check:`` strings of a ``recipe.spec.json``.

    Each hit carries the ``check`` string it came from, so the review can show
    the command itself: a spec check is a command string with no source line to
    point at, and dropping it from the report would hide what blocks.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    hits: list[dict] = []
    for check in _recipe_spec_checks(data):
        for hit in scan_text_for_risky(check):
            hits.append({"pattern": hit["pattern"], "check": check})
    return hits


def _risky_report(
    manifest: Manifest, verifier_map: list[tuple[Path, str]], tier: str
) -> tuple[list[tuple[str, list[dict]]], list[str]]:
    """Risky hits over verifiers, recipe scripts, spec checks and skills.

    Returns ``(report, notes)``. ``report`` is the blocking/warning surface:
    risky hits in code (verifier bodies, recipe scripts, recipe spec checks,
    skill scripts) and in the *code* of every ``.md`` under a recipe or skill.
    Each hit carries ``line`` and ``text`` so the review can print the flagged
    line.

    ``tier`` selects the markdown rule. In **simple**, prose that merely
    mentions a deny pattern is an advisory ``note:`` and never blocks. In
    **secure**, code blocks on every pattern; a risky hit in markdown *prose*
    blocks only when its pattern is a compound command (anything that is not a
    single word per :data:`mini_ork.recipe_builder._WORD_PATTERN`), and a
    single-word prose mention is an advisory ``note:`` exactly as it is in the
    simple tier.
    """
    seen: dict[str, list[dict]] = {}
    notes: list[str] = []
    noted: set[tuple[str, int, str]] = set()

    def add(display: str, hits: list[dict]) -> None:
        for hit in hits:
            if hit:
                seen.setdefault(display, []).append(hit)

    def note(display: str, mentions: list[dict]) -> None:
        for hit in mentions:
            lineno = hit.get("line")
            pattern = hit["pattern"]
            key = (display, lineno, pattern)
            if key in noted:
                continue
            noted.add(key)
            text = (hit.get("text") or "").strip()
            suffix = f": {text[:160]}" if text else ""
            # A whole-file hit has no line: never render a literal ``None``.
            where = f"{display}:{lineno}" if lineno is not None else display
            notes.append(f"note: {where}: prose mentions {pattern}{suffix}")

    def read(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def scan_markdown(display: str, path: Path) -> None:
        code_hits, prose_hits = _markdown_hits(read(path), tier)
        add(display, code_hits)
        if tier == "secure":
            # Code blocks on every pattern. In prose, only a compound command
            # pattern (anything that is not a single word) blocks; a bare-word
            # mention is an advisory note, exactly as it is in the simple tier.
            blocking = [
                hit for hit in prose_hits if not _WORD_PATTERN.match(hit["pattern"])
            ]
            advisory = [
                hit for hit in prose_hits if _WORD_PATTERN.match(hit["pattern"])
            ]
            add(display, [dict(hit, prose=True) for hit in blocking])
            note(display, advisory)
        else:
            note(display, prose_hits)

    for path, display in verifier_map:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        add(display, _text_hits(text))

    for recipe in manifest.recipes:
        for path in manifest.files:
            if not _within(path, recipe):
                continue
            display = path.relative_to(manifest.root).as_posix()
            # An executable file is a program whatever its name: scan the whole
            # file, even when it is named ``*.md``, before the markdown branch
            # can downgrade an embedded script to prose.
            executable = _has_exec_bit(path)
            if path.name.endswith(".md") and not executable:
                scan_markdown(display, path)
                continue
            hits: list[dict] = []
            if path.name.endswith(_SCRIPT_SUFFIXES) or executable:
                hits.extend(_text_hits(read(path)))
            if path.name == "recipe.spec.json":
                # A spec check is a command string, not a source line; keep the
                # pattern and the check string, with no line, so the review can
                # print "spec check: <command>" instead of dropping it.
                hits.extend(
                    {
                        "pattern": hit["pattern"],
                        "line": None,
                        "text": "",
                        "check": hit["check"],
                    }
                    for hit in _recipe_spec_check_hits(path)
                )
            add(display, hits)

    for skill in manifest.skills:
        for path in manifest.files:
            if not _within(path, skill):
                continue
            display = path.relative_to(manifest.root).as_posix()
            executable = _has_exec_bit(path)
            if path.name.endswith(".md") and not executable:
                scan_markdown(display, path)
                continue
            if path.name.endswith(_SCRIPT_SUFFIXES) or executable:
                add(display, _text_hits(read(path)))

    report: list[tuple[str, list[dict]]] = []
    for display in sorted(seen):
        by_key: dict[tuple, dict] = {}
        for hit in seen[display]:
            key = (
                hit["pattern"],
                hit.get("line"),
                hit.get("text"),
                hit.get("prose", False),
                hit.get("check"),
            )
            by_key[key] = hit
        report.append((display, list(by_key.values())))
    return report, notes


def _format_flagged_lines(
    display: str, hits: list[dict], tier: str
) -> list[str]:
    """One printed line for every flagged hit, each naming its source.

    A normal hit prints ``file:line: <the line, truncated>``. Two kinds of hit
    have no single line: a recipe spec check prints ``file: spec check: <the
    check string>``, and a pattern found only by the whole-file pass prints
    ``file: <pattern> (spans lines; no single line contains it)``. Prose hits
    are shown only where they block, and their line states that prose counts.
    Identical renders are printed once.
    """
    out: list[str] = []
    shown: set[str] = set()
    for hit in hits:
        lineno = hit.get("line")
        pattern = hit["pattern"]
        text = hit.get("text") or ""
        check = hit.get("check")
        if check is not None:
            # A spec check is free text and may carry newlines. Collapse all
            # whitespace so it stays one review line and cannot forge extra
            # lines in the report.
            check_text = " ".join(str(check).split())
            rendered = f"{display}: spec check: {check_text[:160]}"
        elif lineno is None:
            rendered = (
                f"{display}: {pattern} "
                "(spans lines; no single line contains it)"
            )
        elif hit.get("prose"):
            if tier != "secure":
                continue
            rendered = (
                f"{display}:{lineno}: prose mentions {pattern} "
                f"(prose counts in the secure tier): {text[:160]}"
            )
        else:
            rendered = f"{display}:{lineno}: {text[:160]}"
        if rendered in shown:
            continue
        shown.add(rendered)
        out.append(rendered)
    return out


def render_review(
    manifest: Manifest, source: ResolvedSource, tier: str
) -> tuple[str, list[tuple[str, list[dict]]]]:
    """Human-readable review plus ``[(display, risky_hits)]`` for the CLI.

    ``tier`` states the markdown rule the install will apply, so the review and
    the outcome agree on which hits block and which are advisory.
    """
    lines: list[str] = []
    lines.append(f"Pack: {manifest.name}")
    lines.append(f"Version: {manifest.version}")
    lines.append(f"Source: {source.display}")
    lines.append(f"Commit: {source.commit or '(local directory)'}")
    lines.append(f"Tier: {tier}")
    if tier == "secure":
        lines.append(
            "Markdown rule: code blocks on every deny pattern; prose blocks "
            "only on a compound command pattern (a single-word mention such "
            "as sudo, ssh or curl is an advisory note)"
        )
    else:
        lines.append(
            "Markdown rule: code hits warn; prose mentions are advisory notes"
        )
    if manifest.description:
        lines.append(f"Description: {manifest.description}")
    lines.append("")

    lines.append("Recipes:")
    if not manifest.recipes:
        lines.append("  (none)")
    for recipe in manifest.recipes:
        rel = recipe.relative_to(manifest.root).as_posix()
        lines.append(f"  - {rel}  ->  recipes/{recipe.name}/")
        refs, _files = _recipe_verifier_refs(recipe, manifest.root)
        if refs:
            lines.append(f"    verifier_refs: {', '.join(refs)}")
    lines.append("")

    lines.append("Verifiers:")
    verifier_map = _verifier_display_map(manifest)
    if not verifier_map:
        lines.append("  (none)")
    for path, display in verifier_map:
        lines.append(f"  - {display}")
    lines.append("")

    if verifier_map:
        lines.append("Verifier contents (first 40 lines):")
        for path, display in verifier_map:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                lines.append(f"  --- {display}: unreadable ({exc}) ---")
                continue
            body = text.splitlines()
            lines.append(f"  --- {display} ---")
            for line in body[:40]:
                lines.append(f"  | {line}")
        lines.append("")

    # A top-level verifier installs to <home>/verifiers/, but recipe execution
    # resolves a node's verifier_ref relative to the recipe directory, so a
    # pack should ship a recipe's verifiers inside that recipe. Say so once per
    # verifier; install behaviour itself is unchanged.
    for verifier in manifest.verifiers:
        display = verifier.relative_to(manifest.root).as_posix()
        lines.append(
            f"note: {display} installs to <home>/verifiers/; a recipe's "
            "verifier_ref resolves relative to the recipe directory, so ship "
            "a verifier a recipe uses inside that recipe"
        )
    if manifest.verifiers:
        lines.append("")

    risky, notes = _risky_report(manifest, verifier_map, tier)

    if risky:
        lines.append("Risky commands:")
        for display, hits in risky:
            patterns = ", ".join(sorted({hit["pattern"] for hit in hits}))
            lines.append(f"  - {display}: {patterns}")
            lines.extend(_format_flagged_lines(display, hits, tier))
    else:
        lines.append("Risky commands: none detected")

    for advisory in notes:
        lines.append(advisory)

    return "\n".join(lines) + "\n", risky


# ─────────────────────────────────────────────────────────────────────────────
# install
# ─────────────────────────────────────────────────────────────────────────────


def _read_line(stdin) -> str:
    if stdin is None:
        return ""
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        return ""
    return line if isinstance(line, str) else ""


def _backup_dir(home: Path, name: str) -> Path:
    root = home / "plugin-backups"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    candidate = root / f"{name}-{stamp}"
    n = 1
    while candidate.exists():
        candidate = root / f"{name}-{stamp}-{n}"
        n += 1
    return candidate


def _mkdir_tracked(path: Path, created: list[Path]) -> None:
    """``mkdir(parents=True, exist_ok=True)`` recording the dirs it creates.

    Directories are recorded shallowest-first, so rollback can remove them
    deepest-first. Only directories that did not exist before are recorded: an
    install never removes a directory that was already there.
    """
    missing: list[Path] = []
    probe = Path(path)
    while probe != probe.parent and not probe.exists() and not probe.is_symlink():
        missing.append(probe)
        probe = probe.parent
    Path(path).mkdir(parents=True, exist_ok=True)
    created.extend(reversed(missing))


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _restore_symlink(src: Path, dest: Path) -> None:
    """Recreate ``dest`` as a symlink with the same target as ``src``."""
    target = os.readlink(src)
    if dest.is_symlink() or dest.exists():
        _remove_path(dest)
    os.symlink(target, dest)


def _copy_tree_no_links(src: Path, dest: Path) -> None:
    """Copy a directory tree, preserving (never following) links.

    Used by rollback to put a backed-up foreign directory back exactly as it
    was: a symlink is recreated with its original target rather than silently
    dropped, so the restore is not lossy.
    """
    dest.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        base = Path(dirpath)
        target_dir = dest / base.relative_to(src)
        target_dir.mkdir(parents=True, exist_ok=True)
        keep: list[str] = []
        for name in dirnames:
            child = base / name
            if child.is_symlink():
                _restore_symlink(child, target_dir / name)
            else:
                keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            child = base / name
            if child.is_symlink():
                _restore_symlink(child, target_dir / name)
            elif child.is_file():
                shutil.copy2(child, target_dir / name)


def _symlinked_ancestor(home: Path, rel: str) -> Path | None:
    """The first symlinked component of ``home / rel``'s parent chain, if any.

    Only existing ancestors are probed; a missing component ends the walk
    (nothing below it can be reached through a link that is not there). The
    destination file itself is not considered — unlinking a symlink removes
    the link, not its target.
    """
    probe = Path(home)
    for part in Path(rel).parts[:-1]:
        probe = probe / part
        if probe.is_symlink():
            return probe
        if not probe.exists():
            # A missing component ends the walk: nothing below it exists, so no
            # deeper component can be reached through a link.
            return None
    return None


def _symlinked_dest(home: Path, rel: str) -> Path | None:
    """A symlink anywhere on ``home / rel`` (parent chain or the leaf)."""
    ancestor = _symlinked_ancestor(home, rel)
    if ancestor is not None:
        return ancestor
    leaf = Path(home) / rel
    return leaf if leaf.is_symlink() else None


def _rollback(
    home: Path,
    placed: list[str],
    backups: list[tuple[Path, str]],
    created_dirs: list[Path] | None = None,
) -> None:
    """Delete what was placed and put the previous content back."""
    for rel in reversed(placed):
        _remove_path(home / rel)
    for backup, rel in backups:
        dest = home / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Copy, not move: the backup stays in plugin-backups for recovery.
        # ``is_symlink`` is tested first because ``is_file``/``is_dir`` would
        # follow the link and restore the wrong thing.
        if backup.is_symlink():
            _restore_symlink(backup, dest)
        elif backup.is_file():
            if dest.exists() or dest.is_symlink():
                _remove_path(dest)
            shutil.copy2(backup, dest)
        elif backup.is_dir():
            if dest.exists() or dest.is_symlink():
                _remove_path(dest)
            _copy_tree_no_links(backup, dest)
    # Directories placement created are removed last, deepest-first. A
    # directory that still holds a restored file is not empty; ``rmdir``
    # refuses it and the tree stays exactly as it was.
    for directory in reversed(list(created_dirs or ())):
        try:
            directory.rmdir()
        except OSError:
            pass


def install(
    source_arg: str,
    *,
    home: Path,
    ref: str | None = None,
    path: str | None = None,
    assume_yes: bool = False,
    replace: bool = False,
    allow_shadow: bool = False,
    as_json: bool = False,
    stdin=None,
    out=sys.stdout,
    err=sys.stderr,
) -> int:
    """Install a pack from a local path, git URL or index name.

    ``path`` (or an index entry's ``path``) names the directory inside the
    source that holds ``mini-ork-pack.yaml``, for a repository of many packs.
    """
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    stdin = sys.stdin if stdin is None else stdin
    review_stream = err if as_json else out

    try:
        tier = load_tier(home)
    except ConfigError as exc:
        err.write(f"mini-ork plugin: {exc}\n")
        return EXIT_USAGE

    if tier == "secure" and assume_yes:
        err.write(
            "mini-ork plugin: secure tier refuses --yes; type the pack name to confirm\n"
        )
        return EXIT_USAGE

    # Expand ``~`` exactly once, up front, and use the expanded path for
    # classification, local resolve and local git clone. A URL is left exactly
    # as given (a URL may legitimately contain a ``~``).
    expanded_source = (
        source_arg if _is_url(source_arg) else os.path.expanduser(source_arg)
    )
    kind = _source_kind(expanded_source)
    index_entry: dict | None = None
    url = expanded_source
    src_ref = ref
    src_path: str | None = path
    expected_sha: str | None = None

    if kind == "index":
        try:
            index_entry = lookup_index(home, source_arg)
        except ConfigError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE
        url = index_entry["git"]
        if src_ref is None:
            entry_ref = index_entry.get("ref")
            src_ref = entry_ref if isinstance(entry_ref, str) else None
        expected_sha = _normalise_sha(index_entry.get("sha256"))
        if src_path is None:
            entry_path = index_entry.get("path")
            src_path = entry_path if isinstance(entry_path, str) else None
    elif kind == "missing":
        err.write(f"mini-ork plugin: {source_arg}: no such file or directory\n")
        return EXIT_USAGE

    if src_path is not None:
        try:
            src_path = _validate_subdir(src_path)
        except ConfigError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE

    git_like = kind in ("git", "index")

    if tier == "secure" and git_like:
        if not src_ref or not _SHA_RE.match(src_ref):
            err.write(
                "mini-ork plugin: secure tier requires --ref to be a full "
                "40-hex commit sha for a git source\n"
            )
            return EXIT_USAGE

    work_root = Path(tempfile.mkdtemp(prefix=".plugin-work-", dir=str(home)))
    try:
        suffix = f"#{src_path}" if src_path else ""
        if kind == "local":
            local_root = Path(expanded_source).resolve()
            resolved = ResolvedSource(
                root=local_root / src_path if src_path else local_root,
                display=f"{source_arg}{suffix}",
                commit=None,
                kind="local",
            )
        else:
            clone_dir = work_root / "src"
            try:
                commit = _clone(url, src_ref, clone_dir)
            except SourceError as exc:
                err.write(f"mini-ork plugin: {exc}\n")
                return EXIT_USAGE
            clone_root = clone_dir.resolve()
            resolved = ResolvedSource(
                root=clone_root / src_path if src_path else clone_root,
                display=f"{url}{suffix}",
                commit=commit,
                kind="git",
            )

        if src_path:
            # The subdirectory must be a real directory of the source, not a
            # symlink pointing out of it, and must hold the manifest.
            source_root = Path(expanded_source).resolve() if kind == "local" else clone_dir.resolve()
            real = resolved.root.resolve()
            if source_root not in real.parents or not real.is_dir():
                err.write(
                    f"mini-ork plugin: {resolved.display}: path {src_path!r} is not a "
                    f"directory inside the source\n"
                )
                return EXIT_USAGE
            if not (resolved.root / MANIFEST_NAME).is_file():
                err.write(f"mini-ork plugin: {resolved.display}: no {MANIFEST_NAME} at {src_path}\n")
                return EXIT_USAGE

        try:
            manifest = load_manifest(resolved.root)
        except ManifestError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE

        try:
            targets = _targets(manifest)
            plan = _copy_plan(manifest, targets)
        except ConfigError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE

        # Engine-recipe shadow guard.
        engine_ids = _engine_recipe_ids()
        for target in targets:
            if target.kind == "recipe" and target.name in engine_ids and not allow_shadow:
                err.write(
                    f"mini-ork plugin: recipe {target.name!r} shadows an engine "
                    "recipe; pass --allow-shadow to install it\n"
                )
                return EXIT_BLOCKED

        # Digest, review and confirmation read only the pack source, so they
        # run before the lock. An exclusive plugins flock held across an
        # interactive prompt would block a concurrent install or remove until
        # whoever is at this terminal answers.
        if tier == "secure" and expected_sha is not None:
            actual = canonical_digest(manifest)
            if actual != expected_sha:
                err.write(
                    "mini-ork plugin: index sha256 mismatch: expected "
                    f"{expected_sha}, computed {actual}\n"
                )
                return EXIT_BLOCKED

        review, risky = render_review(manifest, resolved, tier)
        review_stream.write(review)
        review_stream.flush()
        if risky:
            if tier == "secure":
                err.write(
                    "mini-ork plugin: blocked: risky commands in pack files "
                    f"({len(risky)} file(s))\n"
                )
                return EXIT_BLOCKED
            review_stream.write(
                f"warning: {len(risky)} pack file(s) contain risky commands; "
                "review the flagged lines above\n"
            )

        # Confirmation. The prompt goes to the review stream before stdin is
        # read, so a user at a terminal knows what to type and a piped install
        # still reaches the read with the prompt already emitted.
        if tier == "secure":
            review_stream.write(
                f"Type the pack name ({manifest.name}) to install: "
            )
            review_stream.flush()
            answer = _read_line(stdin)
            if answer.strip() != manifest.name:
                err.write(
                    "mini-ork plugin: confirmation failed: type the pack name "
                    f"{manifest.name!r} to install\n"
                )
                return EXIT_USAGE
        elif not assume_yes:
            review_stream.write(
                f"Install {manifest.name} {manifest.version}? [y/N] "
            )
            review_stream.flush()
            answer = _read_line(stdin)
            if answer.strip().lower() not in ("y", "yes"):
                err.write("mini-ork plugin: aborted (not confirmed)\n")
                return EXIT_BLOCKED

        # Everything below reads and rewrites the lock, so it runs under one
        # exclusive flock: two concurrent installs cannot lose each other's
        # entry. The sidecar is ``plugins.lock.json.lock``; on a platform
        # without ``fcntl`` the writes stay atomic but unserialized.
        kept_stale: list[str] = []
        kept_claimed: list[tuple[str, str]] = []
        skipped_symlink: list[str] = []
        with _lock_plugins(home):
            # Ownership: an existing target not listed in this pack's lock entry
            # is foreign and needs --replace. Re-read under the lock: another
            # process may have claimed a target while this one was at the prompt.
            try:
                lock = read_lock(home)
            except ConfigError as exc:
                err.write(f"mini-ork plugin: {exc}\n")
                return EXIT_USAGE
            owned_files = set((lock.get(manifest.name) or {}).get("files") or {})
            for target in targets:
                existing = home / target.rel
                if (existing.exists() or existing.is_symlink()) and not _target_owned(
                    target.rel, owned_files
                ):
                    if not replace:
                        err.write(
                            f"mini-ork plugin: {target.rel} already exists and is not "
                            f"owned by {manifest.name}; pass --replace to back it up "
                            "and overwrite\n"
                        )
                        return EXIT_BLOCKED

            # Refuse to write through a symlink before anything is moved. The
            # check covers every destination and every existing component of
            # its parent chain under the home; ``--replace`` does not lift it,
            # so a refused install leaves the home byte-identical.
            destination_rels = sorted(
                {rel for rel, _src in plan} | {target.rel for target in targets}
            )
            for rel in destination_rels:
                link = _symlinked_dest(home, rel)
                if link is None:
                    continue
                try:
                    shown = link.relative_to(home).as_posix()
                except ValueError:
                    shown = str(link)
                err.write(
                    "mini-ork plugin: refusing to install through symlinked "
                    f"destination {shown}\n"
                )
                return EXIT_BLOCKED

            # Stage the validated files under the home, then move them into
            # place one at a time. No tree copy: the copy surface is exactly
            # ``plan``, the file list the validator already accepted.
            #
            # Everything from the first backup move to the lock write is one
            # atomic unit: any exception restores placed files and replaced
            # backups, drops the stage dir and reports a rolled-back install.
            stage_root: Path | None = None
            placed: list[str] = []
            backups: list[tuple[Path, str]] = []
            created_dirs: list[Path] = []
            lock_files: dict[str, str] = {}
            backup_dir = _backup_dir(home, manifest.name)
            try:
                stage_root = Path(
                    tempfile.mkdtemp(prefix=".plugin-stage-", dir=str(home))
                )
                for dest_rel, src in plan:
                    dest = stage_root / dest_rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                for staged in _iter_files(stage_root):
                    rel = staged.relative_to(stage_root).as_posix()
                    lock_files[rel] = _sha256_file(staged)

                # A foreign directory target is moved whole, so --replace
                # backs up all of it, not just the files this version carries.
                for target in targets:
                    if not target.is_dir:
                        continue
                    existing = home / target.rel
                    if (
                        (existing.exists() or existing.is_symlink())
                        and not _target_owned(target.rel, owned_files)
                    ):
                        backup = backup_dir / target.rel
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(existing), str(backup))
                        backups.append((backup, target.rel))

                for dest_rel in sorted(lock_files):
                    dest = home / dest_rel
                    if dest.exists() or dest.is_symlink():
                        backup = backup_dir / dest_rel
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(dest), str(backup))
                        backups.append((backup, dest_rel))
                    _mkdir_tracked(dest.parent, created_dirs)
                    shutil.move(str(stage_root / dest_rel), str(dest))
                    placed.append(dest_rel)

                failures: list[tuple[str, list[dict]]] = []
                for target in targets:
                    if target.kind != "recipe":
                        continue
                    from mini_ork.cli.recipes import check_recipe

                    findings = check_recipe(home, target.name)
                    errors = [
                        f for f in findings if f.get("severity") == "error"
                    ]
                    if errors:
                        failures.append((target.name, errors))
                if failures:
                    _rollback(home, placed, backups, created_dirs)
                    for name, errors in failures:
                        for finding in errors:
                            err.write(
                                f"mini-ork plugin: {name}: {finding.get('kind')}: "
                                f"{finding.get('detail')}\n"
                            )
                    err.write(
                        "mini-ork plugin: install rolled back; no pack files remain\n"
                    )
                    return EXIT_BLOCKED

                # Paths another pack's lock entry claims must survive this
                # upgrade: a file this version dropped may still be owned by a
                # pack that installed it later (for example with --replace).
                other_claims: dict[str, str] = {}
                for other_name, other_entry in lock.items():
                    if other_name == manifest.name:
                        continue
                    other_files = (
                        other_entry.get("files")
                        if isinstance(other_entry, dict)
                        else None
                    )
                    if isinstance(other_files, dict):
                        for claimed_rel in other_files:
                            other_claims.setdefault(claimed_rel, other_name)

                # Upgrade: drop files the previous version left behind whose
                # hash still matches the lock; keep and report edited ones.
                previous_files = (
                    lock.get(manifest.name) or {}
                ).get("files") or {}
                removed_stale: list[str] = []
                for rel, expected in previous_files.items():
                    if rel in lock_files:
                        continue
                    if rel in other_claims:
                        kept_claimed.append((rel, other_claims[rel]))
                        continue
                    if _symlinked_ancestor(home, rel) is not None:
                        skipped_symlink.append(rel)
                        continue
                    path = home / rel
                    if not path.is_file():
                        continue
                    if _sha256_file(path) == expected:
                        # Move to the backup dir rather than unlink, so a later
                        # failure in this atomic unit can restore it too, and
                        # so a file dropped by a *successful* upgrade stays
                        # recoverable under plugin-backups/ (documented in
                        # docs/operator/plugins.md, "Upgrades").
                        backup = backup_dir / rel
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(path), str(backup))
                        backups.append((backup, rel))
                        removed_stale.append(rel)
                    else:
                        kept_stale.append(rel)
                _prune_empty_dirs(home, removed_stale)

                entry = {
                    "version": manifest.version,
                    "source": resolved.display,
                    "commit": resolved.commit,
                    "installed_at": _utc_now(),
                    "files": lock_files,
                }
                if src_path:
                    entry["path"] = src_path
                lock[manifest.name] = entry
                write_lock(home, lock)
            except BaseException as exc:
                rollback_error: BaseException | None = None
                try:
                    _rollback(home, placed, backups, created_dirs)
                except BaseException as rb_exc:  # a failed rollback is reported, not hidden
                    rollback_error = rb_exc
                if rollback_error is not None:
                    err.write(
                        "mini-ork plugin: rollback failed "
                        f"({type(rollback_error).__name__}: {rollback_error}); "
                        f"previous files are under {backup_dir}\n"
                    )
                if isinstance(exc, KeyboardInterrupt):
                    # The rollback above has completed; propagate the interrupt.
                    raise
                err.write(
                    f"mini-ork plugin: install failed ({type(exc).__name__}: {exc}); "
                    "rolled back, no pack files remain\n"
                )
                return EXIT_BLOCKED
            finally:
                if stage_root is not None:
                    shutil.rmtree(stage_root, ignore_errors=True)

        for rel, owner in kept_claimed:
            err.write(f"mini-ork plugin: kept {rel} (now owned by {owner})\n")
        for rel in skipped_symlink:
            err.write(
                f"mini-ork plugin: kept {rel} (symlinked parent; not deleted)\n"
            )
        for rel in kept_stale:
            err.write(
                f"mini-ork plugin: kept modified stale file {rel} "
                "(left by the previous version; not deleted)\n"
            )

        if as_json:
            out.write(
                json.dumps(
                    {
                        "name": manifest.name,
                        "version": manifest.version,
                        "source": resolved.display,
                        "commit": resolved.commit,
                        "files": sorted(lock_files),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            out.write(
                f"Installed {manifest.name} {manifest.version} "
                f"({len(lock_files)} file(s))\n"
            )
        return EXIT_OK
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


# ─────────────────────────────────────────────────────────────────────────────
# list / verify / remove
# ─────────────────────────────────────────────────────────────────────────────


def list_packs(home: Path) -> dict:
    return read_lock(home)


def verify_packs(home: Path, name: str | None = None) -> tuple[int, list[dict]]:
    """Re-hash locked files; return ``(exit_code, problems)``."""
    home = Path(home)
    lock = read_lock(home)
    if name is not None and name not in lock:
        raise ConfigError(f"no installed pack named {name!r}")
    entries = {name: lock[name]} if name is not None else lock
    problems: list[dict] = []
    for pack_name, entry in entries.items():
        files = entry.get("files") if isinstance(entry, dict) else None
        if not isinstance(files, dict):
            problems.append(
                {"pack": pack_name, "path": None, "reason": "malformed lock entry"}
            )
            continue
        for rel, expected in files.items():
            path = home / rel
            if not path.is_file():
                problems.append({"pack": pack_name, "path": rel, "reason": "missing"})
            elif _sha256_file(path) != expected:
                problems.append({"pack": pack_name, "path": rel, "reason": "drift"})
    return (EXIT_BLOCKED if problems else EXIT_OK), problems


def remove_pack(home: Path, name: str) -> tuple[int, dict]:
    """Delete locked files whose hash still matches; keep and report the rest."""
    home = Path(home)
    removed: list[str] = []
    kept: list[str] = []
    skipped_symlink: list[str] = []
    missing: list[str] = []
    # Same exclusive lock as install: the read-modify-write must not interleave
    # with a concurrent install of another pack.
    with _lock_plugins(home):
        lock = read_lock(home)
        if name not in lock:
            raise ConfigError(f"no installed pack named {name!r}")
        entry = lock[name]
        files = entry.get("files") if isinstance(entry, dict) else None
        if not isinstance(files, dict):
            raise ConfigError(f"lock entry for {name!r} has no file map")
        for rel, expected in files.items():
            # Never unlink through a symlinked parent: the lock path may point
            # outside the home (for example after an operator moved a target
            # directory). Skip and report it instead.
            if _symlinked_ancestor(home, rel) is not None:
                # A distinct report key: the operator must not be told this
                # was a locally modified file.
                skipped_symlink.append(rel)
                continue
            path = home / rel
            if not path.is_file():
                missing.append(rel)
            elif _sha256_file(path) != expected:
                kept.append(rel)
            else:
                path.unlink()
                removed.append(rel)
        del lock[name]
        write_lock(home, lock)
        # Prune while still holding the lock: releasing it first could let a
        # concurrent install create a parent directory that this pass then
        # rmdir's out from under the file it is about to move in.
        _prune_empty_dirs(home, removed)
    report = {
        "pack": name,
        "removed": sorted(removed),
        "kept": sorted(kept),
        "skipped_symlink": sorted(skipped_symlink),
        "missing": sorted(missing),
    }
    return (EXIT_BLOCKED if kept or skipped_symlink else EXIT_OK), report


def _prune_empty_dirs(home: Path, removed: Iterable[str]) -> None:
    """Remove now-empty directories touched by ``removed`` (never a home root)."""
    protected = {"recipes", "verifiers", "config", "config/skills", "."}
    parents: set[Path] = set()
    for rel in removed:
        parent = (home / rel).parent
        while _within(parent, home) and parent != home:
            parents.add(parent)
            parent = parent.parent
    for directory in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        rel = directory.relative_to(home).as_posix()
        if rel in protected:
            continue
        try:
            next(directory.iterdir())
        except StopIteration:
            try:
                directory.rmdir()
            except OSError:
                pass
        except OSError:
            pass
