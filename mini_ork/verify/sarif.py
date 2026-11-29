"""SARIF 2.1.0 output for mini-ork's deterministic scanners.

``mini-ork fallbacks`` and ``mini_ork.verify.security_scan`` both find a real
problem at a file and line. Text and JSON are fine on a terminal, but GitHub's
Security tab renders an uploaded SARIF file, so the same finding becomes an
annotation on the pull request that introduced it. This module is the one
builder both scanners call; it owns the document shape, the URI normalisation
and the fingerprint, so the two outputs cannot drift.

Hand-rolled on purpose: SARIF's required core is a handful of nested dicts, and
the repository takes no third-party dependency it can avoid. ``json``,
``hashlib`` and ``pathlib`` are the whole stack.

Tiers
-----
* **Simple / local.** ``mini-ork fallbacks --sarif out.sarif`` writes the file
  beside the text output; no server, no network.
* **Secure / CI.** The composite Action at ``action.yml`` uploads the same file
  to GitHub code scanning, where the upload's ``security-events: write``
  permission scopes who may publish it.

A passing scan means no known pattern matched. It does not mean the code is
safe, and neither this module nor the Action claims otherwise.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
INFORMATION_URI = "https://github.com/SourceShift/mini-ork"

_LEVELS = frozenset({"error", "warning", "note"})


def _relative_to_cwd(candidate: Path) -> str | None:
    """``candidate`` as a path under the working directory, or None.

    Both the resolved and the unresolved form are tried: on macOS a ``tmp``
    path may reach the same file through ``/var`` and ``/private/var``, and a
    scan rooted at the working directory should still print repo-relative URIs.
    """
    try:
        bases = [Path.cwd(), Path.cwd().resolve()]
    except OSError:  # pragma: no cover — cwd deleted underneath us
        return None
    variants = [candidate]
    try:
        resolved = candidate.resolve()
    except OSError:  # pragma: no cover — resolution is best-effort
        resolved = None
    if resolved is not None and resolved != candidate:
        variants.append(resolved)
    for variant in variants:
        for base in bases:
            try:
                return variant.relative_to(base).as_posix()
            except ValueError:
                continue
    return None


def _normalize_uri(path: object) -> str:
    """Repo-relative, forward-slashed URI: no backslashes, no leading ``./``."""
    text = str(path).replace("\\", "/")
    candidate = Path(text)
    if candidate.is_absolute():
        text = _relative_to_cwd(candidate) or candidate.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text


def _start_line(value: object) -> int:
    """A 1-based line number; anything missing or non-positive clamps to 1."""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 1
    return max(1, number)


def _fingerprint(rule: str, path: str, line: int) -> str:
    """``sha256('rule:path:line')`` — stable across re-runs of the same finding."""
    return hashlib.sha256(f"{rule}:{path}:{line}".encode("utf-8")).hexdigest()


def build_sarif(
    tool_name: str,
    tool_version: str,
    rules: dict[str, str],
    results: list[dict],
) -> dict:
    """A SARIF 2.1.0 document for one tool run.

    ``rules`` maps a rule id to its ``shortDescription`` text, and every result
    is ``{"rule", "path", "line", "message", "level"}`` with ``level`` one of
    ``error`` / ``warning`` / ``note``. Unknown rule ids are still emitted with
    their ``ruleId`` (SARIF allows it), but only declared rules get a
    ``ruleIndex``, so the array index can never point past the rules table.
    """
    rule_ids = list(rules)
    index_of = {rule_id: position for position, rule_id in enumerate(rule_ids)}
    driver_rules = [
        {"id": rule_id, "shortDescription": {"text": rules[rule_id]}}
        for rule_id in rule_ids
    ]

    sarif_results: list[dict] = []
    for result in results:
        rule_id = str(result["rule"])
        uri = _normalize_uri(result["path"])
        start_line = _start_line(result.get("line"))
        level = result.get("level") or "warning"
        if level not in _LEVELS:
            level = "note"
        entry = {
            "ruleId": rule_id,
            "level": level,
            "message": {"text": str(result["message"])},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": uri},
                    "region": {"startLine": start_line},
                },
            }],
            "partialFingerprints": {
                "primaryLocationLineHash": _fingerprint(rule_id, uri, start_line),
            },
        }
        if rule_id in index_of:
            entry["ruleIndex"] = index_of[rule_id]
        sarif_results.append(entry)

    return {
        "$schema": SCHEMA_URI,
        "version": SARIF_VERSION,
        "runs": [{
            "tool": {"driver": {
                "name": tool_name,
                "version": tool_version,
                "informationUri": INFORMATION_URI,
                "rules": driver_rules,
            }},
            "results": sarif_results,
        }],
    }


def write_sarif(path: str | Path, doc: dict) -> Path:
    """Write ``doc`` as UTF-8 JSON atomically and return the target path.

    A reader (GitHub's upload, another job) never sees a half-written file: the
    JSON goes to a sibling temp file, is flushed and fsynced, then replaced into
    place. A failure removes the temp file and re-raises, so a broken write
    cannot leave a plausible-looking partial SARIF behind.
    """
    target = Path(path)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target
