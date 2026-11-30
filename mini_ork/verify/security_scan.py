"""Scan the added lines of a diff for shipped credentials and dangerous API use.

Only lines the diff ADDS are examined, so a pre-existing problem elsewhere in
the tree never reddens a run that did not write it. A finding records the path,
line, rule id and a fixed redacted placeholder — the matched text itself is
never carried into a verdict file.

A ``# sec-allow: <rule>`` marker only excuses a finding when the identical line
already existed at the revision the diff is measured against. A marker on an
added line is a self-granted waiver: it excuses nothing and is itself reported
as a ``self-waiver`` finding. Without base lines the scan fails closed — every
marker is treated as added.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Collection, Iterable, Mapping

from mini_ork.verify.gaming_scan import added_lines, unquote_git_path
from mini_ork.verify.sarif import build_sarif, write_sarif
from mini_ork.version import __version__

#: Suffixes of data files whose unquoted credential keys are matched by the
#: path-scoped ``credential-literal`` forms below. A ``PASSWORD=...`` line in a
#: Markdown note is documentation; the same line in ``.env`` is a secret.
#: ``.env`` also admits its variants — ``.env.local``, ``.env.production``.
_DATA_SUFFIXES = (".env", ".json", ".yaml", ".yml")

#: ``(rule, pattern, why, path_suffixes)``. ``path_suffixes`` is ``None`` for a
#: rule that applies everywhere. Rule ids may repeat when one id carries several
#: matchers with different path scopes (``scan_added`` de-duplicates findings).
RULES: tuple[tuple[str, str, str, tuple[str, ...] | None], ...] = (
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key material", None),
    ("aws-access-key", r"\bAKIA[0-9A-Z]{16}\b", "AWS access key id", None),
    ("github-token", r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "GitHub token", None),
    ("provider-api-key", r"\bsk-[A-Za-z0-9_-]{20,}\b", "provider API key", None),
    ("slack-token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b", "Slack token", None),
    ("credential-literal", r"(?i)\b(?:password|passwd|secret|api_key|apikey|access_token)\b\s*[:=]\s*[\"'][^\"']{8,}[\"']", "credential literal", None),
    # Dotenv assignment. The value must be a literal, not a ``${VAR}``/``$VAR``
    # reference: a config that names the env var holding a secret is not one.
    ("credential-literal", r"^[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY)[A-Z0-9_]*\s*=\s*(?!\$\{?)\S{8,}", "credential literal in a data file", _DATA_SUFFIXES),
    # JSON/YAML key, case-insensitive. The key starts a line, a YAML list item or
    # a flow/JSON object member (after ``{`` or ``,``), and is matched exactly:
    # ``api_key_env: GLM_API_KEY`` names a variable, it does not carry a secret.
    # The ``${VAR}`` guard sits after the optional opening quote, so a quoted
    # reference (``"password": "${DB_PASSWORD}"``) is not a literal either.
    ("credential-literal", r"(?i)(?:^|[{,])[ \t]*(?:-[ \t]+)?[\"']?(?:password|passwd|secret|api_key|apikey|access_token|token)[\"']?[ \t]*:[ \t]*[\"']?(?!\$\{?)[^\s\"'#,]{8,}", "credential literal in a data file", _DATA_SUFFIXES),
    ("world-writable", r"\bchmod\s+(?:-R\s+)?(?:0?777|a\+rwx)\b|\bchmod\s*\([^)]*\b0[oO][0-7]*?777\b", "world-writable permission", None),
    ("tls-verify-off", r"\bverify\s*=\s*False\b", "TLS verification disabled", None),
    # ``shell=<identifier>`` only as a keyword argument (preceded by ``(``, ``,``
    # or the start of a line — a multi-line call puts each kwarg on its own line
    # — with no space around ``=``, which is what a call looks like and an
    # assignment such as ``shell = Path(...)`` does not), and never for the
    # literal values ``True``/``False``/``None``: ``shell=False`` runs no shell.
    ("shell-exec", r"\bos\.system\(|\bshell\s*=\s*True\b|(?:^|[(,])[ \t]*shell=(?!True\b|False\b|None\b)[A-Za-z_]\w*", "shell execution", None),
    # A call, not a definition: ``def eval(self)`` / ``async def exec(...)``
    # names a method, and ``obj.eval()`` is somebody else's API.
    ("eval-exec", r"(?<!\.)(?<!def )\b(?:eval|exec)\(", "eval/exec of data", None),
    ("os-popen", r"\bos\.popen\(", "shell execution via os.popen", None),
    # Only the actual ``Loader=`` keyword excuses a load; a comment that merely
    # mentions SafeLoader does not.
    ("yaml-unsafe", r"\byaml\.unsafe_load\(|\byaml\.load\((?!.*Loader\s*=\s*(?:yaml\.)?C?SafeLoader)", "unsafe YAML load", None),
    ("unsafe-deserialization", r"\b(?:pickle|marshal)\.loads\(", "unsafe deserialization", None),
)

_COMPILED = tuple(
    (rule, re.compile(pattern), why, suffixes)
    for rule, pattern, why, suffixes in RULES
)

_SELF_WAIVER_WHY = "sec-allow marker added by the change under review"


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


def _path_matches(path: str, suffixes: tuple[str, ...] | None) -> bool:
    """True when a rule's path scope admits ``path`` (``None`` = any path).

    The ``.env`` suffix also admits its variants (``.env.local``,
    ``.env.production``, ``prod.env``): an endswith check on the bare suffix
    would miss the most common dotenv filenames.
    """
    if suffixes is None:
        return True
    lowered = path.lower()
    base = lowered.rsplit("/", 1)[-1]
    for suffix in suffixes:
        if suffix == ".env":
            if base == ".env" or base.startswith(".env.") or base.endswith(".env"):
                return True
        elif lowered.endswith(suffix):
            return True
    return False


def scan_added(
    added: Mapping[str, Mapping[int, str]],
    base_lines: Mapping[str, Collection[str]] | None = None,
) -> list[Finding]:
    """Findings for every added line, sorted by ``(path, line, rule)``.

    ``base_lines`` maps a path to the stripped line texts present at the
    revision the diff is measured against. A ``# sec-allow:`` marker excuses a
    rule only when its exact (stripped) line already existed at base. When
    ``base_lines`` is ``None`` the scan fails closed: no marker excuses, and a
    marker that tries to excuse a rule the line actually trips yields an extra
    ``self-waiver`` finding on that line.
    """
    findings: list[Finding] = []
    for path in sorted(added):
        lines = added[path]
        base_texts: Collection[str] | None = (
            None if base_lines is None else base_lines.get(path, ())
        )
        for lineno in sorted(lines):
            text = lines[lineno].strip()
            if not text:
                continue
            excused = allowance(text)
            self_waived = False
            for rule, pattern, why, suffixes in _COMPILED:
                if not _path_matches(path, suffixes):
                    continue
                if not pattern.search(text):
                    continue
                if rule in excused:
                    if base_texts is not None and text in base_texts:
                        continue  # the identical marker line existed at base
                    self_waived = True  # a marker on an added line excuses nothing
                findings.append(Finding(path, lineno, rule, why))
            if self_waived:
                findings.append(
                    Finding(path, lineno, "self-waiver", _SELF_WAIVER_WHY)
                )
    findings.sort(key=lambda finding: (finding.path, finding.line, finding.rule))
    # Two matchers may share a rule id (credential-literal in a data file can
    # match both the quoted and the unquoted form); a line is reported once.
    deduped: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()
    for finding in findings:
        key = (finding.path, finding.line, finding.rule)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(finding)
    return deduped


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


_BINARY_MARKER_RE = re.compile(r"^Binary files (?:.*?) and (.*) differ$")


def _binary_marker_paths(diff_text: str) -> list[str]:
    """Paths git refused to render, reported as ``Binary files … differ``.

    ``git diff --text`` forces a render, but the marker still appears for a
    file git will not treat as text at all — a submodule or a typechange. The
    path on the right of ``and`` is the post-change one, relative to the gate's
    root because the diff is produced with ``--relative``.
    """
    paths: list[str] = []
    for raw in diff_text.splitlines():
        match = _BINARY_MARKER_RE.match(raw)
        if match is None:
            continue
        target = unquote_git_path(match.group(1).strip())
        if target.startswith("b/"):
            target = target[2:]
        if target and target != "/dev/null":
            paths.append(target)
    return paths


def _has_nul(lines: Mapping[int, str]) -> bool:
    """True when a rendered "text" line still carries a NUL — i.e. binary data."""
    return any("\x00" in line for line in lines.values())


_DIFF_TARGET_MARKER = " b/"


def _diff_target(raw: str) -> str | None:
    """The post-change path of a ``diff --git a/<p> b/<p>`` header, or None."""
    index = raw.rfind(_DIFF_TARGET_MARKER)
    if index == -1:
        index = raw.rfind(' "b/')
        if index == -1:
            return None
    target = unquote_git_path(raw[index + 1:].strip())
    return target[2:] if target.startswith("b/") else target


def _new_file_paths(diff_text: str) -> set[str]:
    """Paths the diff introduces (git marks them ``new file mode``).

    Such a path cannot exist at base, so asking ``git show`` about it can only
    fail. Discovering them from the diff avoids one doomed subprocess each.
    """
    paths: set[str] = set()
    current: str | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            current = _diff_target(raw)
            continue
        if raw.startswith("new file mode") and current is not None:
            paths.add(current)
            current = None
    return paths


def _base_lines(
    root: str, base: str, paths: Iterable[str]
) -> dict[str, set[str]]:
    """Stripped line texts per path at the revision the diff compares against.

    ``<rev>`` is ``base`` when given and ``HEAD`` otherwise, mirroring
    ``git diff``. A path that is new in the change — or that ``git show`` cannot
    read — has an empty set, so a marker on it is never honoured.
    """
    rev = base or "HEAD"
    prefix = _repo_prefix(root)
    result: dict[str, set[str]] = {}
    for path in paths:
        repo_path = f"{prefix}/{path}" if prefix else path
        rc, text = _git(root, "show", f"{rev}:{repo_path}")
        result[path] = (
            {line.strip() for line in text.splitlines()} if rc == 0 else set()
        )
    return result


def collect_added(
    root: str, base: str, only: Iterable[str] | None = None, *,
    with_base: bool = False,
) -> tuple:
    """``build_added`` plus a ``measured`` flag: False when git failed.

    ``only`` bounds the untracked-file harvest to a known change surface. A
    checkout carries untracked directories that are not source at all (run
    records, build output, a vendored tree), and reading every one of them in
    full costs time and memory for lines no caller asked for. ``None`` means
    "read every untracked file", which is what the CLI does.

    With ``with_base`` the return grows to ``(added, unreadable, measured,
    base_lines, unscanned)``; without it the historical 3-tuple is returned so
    callers that unpack three values keep working. ``base_lines`` and
    ``unscanned`` are what a caller needs to honour pre-existing markers and to
    abstain on a path the scan could not read.
    """
    # ``--no-ext-diff``/``--no-textconv`` are load-bearing: both are driven by
    # repo-controlled config and attributes, so a repository being audited could
    # otherwise make its own diff render empty and pass the gate by hiding the
    # lines it added. ``--text`` forces a render so binary data is seen (and
    # then withheld as unscanned) rather than silently skipped.
    # ``--relative`` makes the diff speak the same coordinates as the surface:
    # paths relative to the gate's root, even when the root is a subdirectory.
    diff_args = [
        "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--relative",
        "--text", "-U0",
    ]
    if base:
        diff_args.append(base)
    rc, diff_text = _git(root, *diff_args)
    if rc != 0:
        return ({}, [], False, {}, []) if with_base else ({}, [], False)

    added = added_lines(diff_text)

    rc, status_text = _git(root, "status", "--porcelain", "-z", "-uall")
    if rc != 0:
        return ({}, [], False, {}, []) if with_base else ({}, [], False)

    surface = None if only is None else {
        path.replace("\\", "/") for path in only
    }

    unreadable: list[str] = []
    untracked: set[str] = set()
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
        untracked.add(rel)

    # A path the scan could not read is not a clean path. Both a diff marker and
    # a NUL byte in the rendered "text" say the same thing: binary, unscanned.
    unscanned_paths = set(_binary_marker_paths(diff_text))
    unscanned_paths.update(path for path in added if _has_nul(added[path]))
    for path in unscanned_paths:
        added.pop(path, None)

    if not with_base:
        return added, unreadable, True
    # A path this change introduces cannot exist at base: its base lines are
    # empty by definition, and asking git about it is a doomed subprocess.
    known_new = untracked | _new_file_paths(diff_text)
    base_lines = _base_lines(
        root, base, [path for path in added if path not in known_new]
    )
    for path in known_new:
        if path in added:
            base_lines[path] = set()
    unscanned = [
        {"path": path, "reason": "binary"} for path in sorted(unscanned_paths)
    ]
    return added, unreadable, True, base_lines, unscanned


def build_added(
    root: str, base: str, only: Iterable[str] | None = None, *,
    with_base: bool = False,
) -> tuple:
    """Added lines for the run's change surface, plus unreadable paths.

    Any git non-zero exit yields ``({}, [])`` — the caller decides that this is
    an abstention, not that the diff is clean. With ``with_base`` the return is
    ``(added, unreadable, base_lines, unscanned)``.
    """
    if with_base:
        added, unreadable, _measured, base_lines, unscanned = collect_added(
            root, base, only, with_base=True
        )
        return added, unreadable, base_lines, unscanned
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

    added, unreadable, measured, base_lines, unscanned = collect_added(
        args.root, args.base, with_base=True
    )
    if not measured:
        # Nothing was scanned, so there is nothing honest to put in a SARIF
        # file: an empty result set would read as "clean". Exit 3, write none.
        print(json.dumps({
            "findings": [], "count": 0, "unreadable": [], "unscanned": [],
        }))
        return 3

    findings = scan_added(added, base_lines)
    if args.sarif:
        # The SARIF message is the rule's rationale. ``Finding.text`` is the
        # redacted placeholder and is deliberately never copied into the file.
        # First occurrence wins: a rule id repeated for a path-scoped matcher
        # keeps its general rationale. ``self-waiver`` is emitted by logic, not
        # a RULES regex, so it is declared only when a finding actually uses it
        # — declaring a rule no result refers to would widen the driver table
        # beyond the rules the scan can produce.
        descriptions: dict[str, str] = {}
        for rule, _pattern, why, _suffixes in RULES:
            descriptions.setdefault(rule, why)
        if any(finding.rule == "self-waiver" for finding in findings):
            descriptions["self-waiver"] = _SELF_WAIVER_WHY
        doc = build_sarif(
            "mini-ork-security-scan",
            __version__,
            descriptions,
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
        "unscanned": unscanned,
    }))
    if findings:
        return 1
    # An unscanned path means the scan does not cover the whole change: exiting
    # 0 would read as "clean", which is the claim it cannot make.
    return 3 if unscanned else 0


if __name__ == "__main__":
    sys.exit(main())
