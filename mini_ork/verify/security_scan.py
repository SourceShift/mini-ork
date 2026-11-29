"""Scan the added lines of a diff for shipped credentials and dangerous API use.

Only lines the diff ADDS are examined, so a pre-existing problem elsewhere in
the tree never reddens a run that did not write it. A finding records the path,
line, rule id and a fixed redacted placeholder — the matched text itself is
never carried into a verdict file.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Mapping

from mini_ork.verify.gaming_scan import added_lines
from mini_ork.verify.sarif import build_sarif, write_sarif
from mini_ork.version import __version__

RULES: tuple[tuple[str, str, str], ...] = (
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key material"),
    ("aws-access-key", r"\bAKIA[0-9A-Z]{16}\b", "AWS access key id"),
    ("github-token", r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "GitHub token"),
    ("provider-api-key", r"\bsk-[A-Za-z0-9_-]{20,}\b", "provider API key"),
    ("slack-token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b", "Slack token"),
    ("credential-literal", r"(?i)\b(?:password|passwd|secret|api_key|apikey|access_token)\b\s*[:=]\s*[\"'][^\"']{8,}[\"']", "credential literal"),
    ("world-writable", r"\bchmod\s+(?:-R\s+)?(?:0?777|a\+rwx)\b", "world-writable permission"),
    ("tls-verify-off", r"\bverify\s*=\s*False\b", "TLS verification disabled"),
    ("shell-exec", r"\bos\.system\(|\bshell\s*=\s*True\b", "shell execution"),
    ("unsafe-deserialization", r"\b(?:pickle|marshal)\.loads\(|\byaml\.load\(", "unsafe deserialization"),
)

_COMPILED = tuple(
    (rule, re.compile(pattern), why) for rule, pattern, why in RULES
)


@dataclass(frozen=True)
class Finding:
    path: str  # repo-relative, forward slashes
    line: int  # 1-based line number in the new file
    rule: str  # one of RULES
    why: str  # human-readable rationale
    text: str = "<redacted>"  # never the matched text


_ALLOWANCE_RE = re.compile(
    r"#\s*sec-allow:\s*([A-Za-z0-9_-]+(?:\s*,\s*[A-Za-z0-9_-]+)*)"
)


def allowance(line_text: str) -> frozenset[str]:
    """The rule ids excused on this line by a ``# sec-allow:`` marker."""
    match = _ALLOWANCE_RE.search(line_text)
    if match is None:
        return frozenset()
    return frozenset(
        part.strip() for part in match.group(1).split(",") if part.strip()
    )


def scan_added(added: Mapping[str, Mapping[int, str]]) -> list[Finding]:
    """Findings for every added line, sorted by ``(path, line, rule)``."""
    findings: list[Finding] = []
    for path in sorted(added):
        lines = added[path]
        for lineno in sorted(lines):
            text = lines[lineno].strip()
            if not text:
                continue
            excused = allowance(text)
            for rule, pattern, why in _COMPILED:
                if rule in excused:
                    continue
                if pattern.search(text):
                    findings.append(Finding(path, lineno, rule, why))
    findings.sort(key=lambda finding: (finding.path, finding.line, finding.rule))
    return findings


def _git(root: str, *args: str) -> tuple[int, str]:
    """Run git without raising. Returns ``(rc, stdout)``."""
    try:
        proc = subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return 127, ""
    return proc.returncode, proc.stdout or ""


def _repo_prefix(root: str) -> str:
    """``root``'s path inside its repository, without a trailing slash.

    Git reports paths from the repository root even under ``-C <subdir>``, so a
    gate rooted at a subdirectory would join ``pkg/sub/a.py`` onto ``pkg/sub``
    and read a path that does not exist — every changed file becomes
    "unreadable" and nothing is scanned.
    """
    rc, out = _git(root, "rev-parse", "--show-prefix")
    return out.strip().rstrip("/") if rc == 0 else ""


def _untracked_paths(status_text: str, prefix: str = "") -> list[str]:
    """Root-relative, forward-slashed paths for ``??`` entries in porcelain.

    ``status -z`` is required, not cosmetic: without it git quotes any path that
    contains a space, a quote or a non-ASCII byte and C-escapes the contents
    (``"odd name \\303\\274.py"``). De-quoting that by stripping the quotes yields
    a name that does not exist on disk, so the file is reported unreadable and
    its lines are never scanned — a rename is enough to hide a credential.
    With ``-z`` the path arrives verbatim, NUL-terminated, and quoting is off.
    """
    paths: list[str] = []
    for record in status_text.split("\x00"):
        if not record.startswith("?? "):
            continue
        rel = record[3:].strip()
        if not rel:
            continue
        rel = rel.replace("\\", "/")
        if prefix:
            head = prefix + "/"
            if not rel.startswith(head):
                continue  # outside the gate's root
            rel = rel[len(head):]
        paths.append(rel)
    return paths


def collect_added(
    root: str, base: str, only: Iterable[str] | None = None
) -> tuple[dict[str, dict[int, str]], list[str], bool]:
    """``build_added`` plus a ``measured`` flag: False when git failed.

    ``only`` bounds the untracked-file harvest to a known change surface. A
    checkout carries untracked directories that are not source at all (run
    records, build output, a vendored tree), and reading every one of them in
    full costs time and memory for lines no caller asked for. ``None`` means
    "read every untracked file", which is what the CLI does.
    """
    # ``--no-ext-diff``/``--no-textconv`` are load-bearing: both are driven by
    # repo-controlled config and attributes, so a repository being audited could
    # otherwise make its own diff render empty and pass the gate by hiding the
    # lines it added.
    # ``--relative`` makes the diff speak the same coordinates as the surface:
    # paths relative to the gate's root, even when the root is a subdirectory.
    diff_args = [
        "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--relative", "-U0",
    ]
    if base:
        diff_args.append(base)
    rc, diff_text = _git(root, *diff_args)
    if rc != 0:
        return {}, [], False

    added = added_lines(diff_text)

    rc, status_text = _git(root, "status", "--porcelain", "-z", "-uall")
    if rc != 0:
        return {}, [], False

    surface = None if only is None else {
        path.replace("\\", "/") for path in only
    }

    unreadable: list[str] = []
    prefix = _repo_prefix(root)
    for rel in _untracked_paths(status_text, prefix):
        if rel in added:
            continue
        if surface is not None and rel not in surface:
            continue
        try:
            text = (Path(root) / rel).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            # Missing on disk (deleted after staging): report, never drop.
            unreadable.append(rel)
            continue
        added[rel] = {
            i: line for i, line in enumerate(text.splitlines(), start=1)
        }

    return added, unreadable, True


def build_added(
    root: str, base: str, only: Iterable[str] | None = None
) -> tuple[dict, list[str]]:
    """Added lines for the run's change surface, plus unreadable paths.

    Any git non-zero exit yields ``({}, [])`` — the caller decides that this is
    an abstention, not that the diff is clean.
    """
    added, unreadable, _measured = collect_added(root, base, only)
    return added, unreadable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="security-scan",
        description="Report credentials and dangerous API use on added lines.",
    )
    parser.add_argument("--root", default=".", metavar="DIR",
                        help="repository root to scan")
    parser.add_argument("--base", default="", metavar="REF",
                        help="base revision for the diff")
    parser.add_argument("--sarif", default=None, metavar="FILE",
                        help="write the findings as SARIF 2.1.0 to FILE")
    args = parser.parse_args(argv)

    added, unreadable, measured = collect_added(args.root, args.base)
    if not measured:
        # Nothing was scanned, so there is nothing honest to put in a SARIF
        # file: an empty result set would read as "clean". Exit 3, write none.
        print(json.dumps({"findings": [], "count": 0, "unreadable": []}))
        return 3

    findings = scan_added(added)
    if args.sarif:
        # The SARIF message is the rule's rationale. ``Finding.text`` is the
        # redacted placeholder and is deliberately never copied into the file.
        doc = build_sarif(
            "mini-ork-security-scan",
            __version__,
            {rule[0]: rule[2] for rule in RULES},
            [
                {"rule": finding.rule, "path": finding.path, "line": finding.line,
                 "message": finding.why, "level": "error"}
                for finding in findings
            ],
        )
        try:
            write_sarif(args.sarif, doc)
        except OSError as exc:
            sys.stderr.write(
                f"security-scan: cannot write SARIF to {args.sarif}: {exc}\n")
            return 2
    print(json.dumps({
        "findings": [asdict(finding) for finding in findings],
        "count": len(findings),
        "unreadable": unreadable,
    }))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
