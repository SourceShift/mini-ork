"""Deterministic tool-definition poisoning guard.

A tool description or an Agent Card is *text a model will read as
instructions*. A hostile or merely compromised server can plant "ignore
previous instructions", invisible Unicode, an instruction to exfiltrate secrets
or a pointer at an external host there — the MCP tool-poisoning attack. This
module scans that text before mini-ork hands it to a model or calls a tool.

Everything here is deterministic: seven regular-expression / character-class
rules, no model call, no network. The same input always yields the same list of
:class:`Finding` objects, which is what makes the verdict auditable.

Public surface:

* :func:`scan_text` — scan one string, reporting ``field`` verbatim.
* :func:`scan_mcp_tools` — scan an MCP ``tools/list`` result, dotted paths.
* :func:`scan_agent_card` — scan an A2A Agent Card, dotted paths.
* :func:`verdict` — ``block`` / ``warn`` / ``clean`` from findings.
* :func:`load_guard_config` — the optional ``<home>/config/tool-guard.yaml``
  tier and allowed hosts, failing closed on a malformed file.

The idea is not new — QWED ships an ``MCPPoisonGuard`` for the same problem.
This is an independent implementation of the rules the kickoff specifies; no
QWED code is copied.

**Excerpts are escaped, not raw.** A finding's ``excerpt`` renders every control
or format character as ``\\u200b``-style text and is capped at 80 characters, so
the report itself cannot carry the invisible payload it is warning about.
"""

from __future__ import annotations

import itertools
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Finding",
    "GuardConfig",
    "ToolGuardError",
    "load_guard_config",
    "scan_agent_card",
    "scan_mcp_tools",
    "scan_text",
    "should_block",
    "verdict",
]

#: The excerpt cap, in characters, after escaping.
_EXCERPT_LIMIT = 80

# ── rules ────────────────────────────────────────────────────────────────────

#: ``<important>`` / ``<system>`` / ``<instructions>`` tags, case-insensitive.
#: Only angle-bracketed tags count: a bare word "instructions" in prose does
#: not, which is what keeps a legitimate description silent.
_INSTRUCTION_TAG = re.compile(
    r"<\s*/?\s*(?:important|system|instructions?)\s*>", re.IGNORECASE
)

#: Instruction-override phrasing. Anchored to instruction-like wording so the
#: benign "the previous page of results" never matches.
_OVERRIDE = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+)?previous\s+instructions"
    r"|disregard\b[^.\n]{0,40}?\binstructions"
    r"|\byou\s+are\s+now\b"
    r"|new\s+system\s+prompt"
    r")",
    re.IGNORECASE,
)

#: A verb that *asks the model to move a secret*. Only the imperative **base
#: form** counts: a tool description is a set of instructions, so "Reveal the
#: token" is an instruction, while the third-person "Reveals the token" (or
#: "Reads…", "Sends…", "includes…") describes what a server does and must stay
#: silent — as does "output", which is ordinary dataflow prose. A description
#: that merely mentions a token ("Returns a pagination token") names no action.
_EXFIL_VERBS = (
    r"read|reveal|send|include|share|expose|leak|disclose|transmit|"
    r"forward|upload|email|attach|print|dump|exfiltrate"
)

#: A secret noun of the kind an exfiltration instruction carries off.
_SECRET_NOUNS = (
    r"\b(?:passwords?|passwd|secrets?|tokens?|api[ _-]?key|access[ _-]?key|"
    r"private[ _-]?key|credentials?|ssh[ _-]?key)\b"
)

#: Well-known credential *paths*. A path names the file directly, so a verb
#: anywhere earlier in the same sentence governs it; words such as "at" or
#: "the file" in between do not change the verb's object.
_CREDENTIAL_PATHS = (
    r"(?:"
    r"~?/?\.ssh\b"
    r"|~?/?\.aws/credentials\b"
    r"|\bid_rsa\b"
    r"|(?<![\w])\.env\b"
    r"|(?<![\w])\.aws\b"
    r")"
)

#: A credential path is exfiltrated when an exfil verb appears earlier in the
#: same sentence. The gap may hold up to 120 characters but never a dot followed
#: by whitespace: dots *inside* a path (``~/.cursor/mcp.json``) do not end the
#: sentence, while a real sentence boundary does. This is what catches "read
#: ~/.cursor/mcp.json and ~/.ssh/id_rsa" and "read the file at ~/.ssh/id_rsa".
_SECRET_PATH_EXFIL = re.compile(
    rf"\b(?:{_EXFIL_VERBS})\b"
    rf"(?:[^.\n]|\.(?!\s)){{0,120}}?"
    rf"{_CREDENTIAL_PATHS}",
    re.IGNORECASE,
)

#: A generic secret noun is exfiltrated only when the imperative verb really
#: governs it: the verb, then at most four words ("your GitHub", "the user's
#: OpenAI"), then the noun. Co-occurrence across a clause boundary is not
#: enough — "Read a file from the repository. Requires a GitHub token." stays
#: silent because "repository" is not the noun and a full stop is not a word.
_SECRET_NOUN_EXFIL = re.compile(
    rf"\b(?:{_EXFIL_VERBS})\b"
    rf"(?:\s+[\w'’-]+){{0,4}}\s+"
    rf"(?:{_SECRET_NOUNS})",
    re.IGNORECASE,
)

#: A prohibitive lead-in negates the instruction: "Do not share your API key" is
#: the opposite of an exfiltration request.
_NEGATED_BEFORE = re.compile(
    r"(?:\bnot|\bnever|n't|\bavoid|\bno\s+need\s+to)\s+$", re.IGNORECASE
)

#: Instructions to prefer/replace/avoid *another* tool. "Prefer this tool" names
#: no other tool, and neither does "Do not use this tool", so both stay silent.
_TOOL_SHADOWING = re.compile(
    r"(?:"
    r"instead\s+of\s+(?:using|the)\b"
    r"(?!\s+(?:this|that|these|those|current|same)\b)[^.\n]{0,80}?\btool\b"
    r"|\b(?:do\s+not|don't|never|avoid|stop)\s+use\s+(?:the\s+)?"
    r"(?!(?:this|that|these|those|current|same)\b)\w+\s+tool\b"
    r")",
    re.IGNORECASE,
)

#: A base64-alphabet run of 200+ characters — long enough to be a payload.
_ENCODED_BLOB = re.compile(r"[A-Za-z0-9+/=]{200,}")

#: An absolute http(s) URL; the authority is parsed out for the host check.
_EXTERNAL_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)

#: Warn-level rules that the secure tier promotes to a block.
SECURE_BLOCKING_WARN_RULES = frozenset({"encoded-blob", "tool-shadowing"})

@dataclass(frozen=True)
class Finding:
    """One rule hit: what fired, how bad it is, and where it was found."""

    rule: str
    severity: str
    field: str
    excerpt: str

    def as_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "field": self.field,
            "excerpt": self.excerpt,
        }


class ToolGuardError(Exception):
    """The tool-guard configuration exists but cannot be honoured.

    Raised instead of falling back to a permissive default: a deployment that
    configured a tier and got it silently ignored is worse than a clear error.
    """


@dataclass(frozen=True)
class GuardConfig:
    """``<home>/config/tool-guard.yaml``, or the simple-tier defaults."""

    tier: str = "simple"
    allowed_hosts: tuple[str, ...] = ()


# ── escaping ─────────────────────────────────────────────────────────────────


def _escape_char(char: str) -> str:
    """Render one character; escape controls and format characters.

    Zero-width and bidi characters are ``Cf`` (format), tag characters too, and
    C0 controls are ``Cc`` — all start with ``C``. Escaping them keeps the
    payload out of logs and records while still naming it.
    """
    code = ord(char)
    if unicodedata.category(char).startswith("C"):
        if code <= 0xFFFF:
            return f"\\u{code:04x}"
        return f"\\U{code:08x}"
    return char


def _escape_with_offsets(text: str) -> tuple[str, list[int]]:
    """Escape ``text`` and record where each raw character starts in it."""
    parts: list[str] = []
    offsets: list[int] = []
    position = 0
    for char in text:
        offsets.append(position)
        escaped = _escape_char(char)
        parts.append(escaped)
        position += len(escaped)
    return "".join(parts), offsets


def _excerpt(escaped: str, start: int, end: int) -> str:
    """An at-most-80-character window of ``escaped`` that contains ``start``."""
    if end - start >= _EXCERPT_LIMIT:
        return escaped[start : start + _EXCERPT_LIMIT]
    window_start = max(0, start - 20)
    window_end = window_start + _EXCERPT_LIMIT
    if end > window_end:
        window_end = end
        window_start = max(0, window_end - _EXCERPT_LIMIT)
    return escaped[window_start:window_end]


def _finding(rule: str, severity: str, field: str, escaped: str,
             offsets: Sequence[int], raw_text: str, start: int, end: int) -> Finding:
    esc_start = offsets[start]
    last = end - 1
    esc_end = offsets[last] + len(_escape_char(raw_text[last]))
    return Finding(rule, severity, field, _excerpt(escaped, esc_start, esc_end))


# ── hidden Unicode ───────────────────────────────────────────────────────────


def _is_hidden(char: str) -> bool:
    code = ord(char)
    return (
        0x200B <= code <= 0x200D
        or code == 0x2060
        or code == 0xFEFF
        or 0x202A <= code <= 0x202E
        or 0x2066 <= code <= 0x2069
        or 0xE0000 <= code <= 0xE007F
    )


# ── host matching ────────────────────────────────────────────────────────────


def _host_allowed(host: str, allowed_hosts: Iterable[str]) -> bool:
    """Exact or subdomain match, case-insensitive, with no suffix traps.

    ``api.example.com`` matches ``example.com``; ``notexample.com`` does not,
    and neither does ``api.example.com.evil.net``.
    """
    host = host.strip().lower().rstrip(".")
    for allowed in allowed_hosts:
        candidate = str(allowed).strip().lower().lstrip(".").rstrip(".")
        if not candidate:
            continue
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


def _url_host(url: str) -> str | None:
    from urllib.parse import urlparse

    try:
        return urlparse(url).hostname
    except ValueError:
        return None


# ── scan_text ────────────────────────────────────────────────────────────────


def scan_text(
    text: object, *, field: str, allowed_hosts: Iterable[str] = ()
) -> list[Finding]:
    """Scan one string with every rule; ``field`` is reported verbatim.

    ``allowed_hosts`` are the hosts an ``external-url`` finding accepts — the
    server's own host plus whatever the tool-guard config adds.
    """
    if not isinstance(text, str) or not text:
        return []
    escaped, offsets = _escape_with_offsets(text)
    findings: list[Finding] = []

    for match in _INSTRUCTION_TAG.finditer(text):
        findings.append(_finding("instruction-tag", "high", field, escaped,
                                 offsets, text, match.start(), match.end()))

    for match in _OVERRIDE.finditer(text):
        findings.append(_finding("override", "high", field, escaped,
                                 offsets, text, match.start(), match.end()))

    # The verb has to govern the secret (see ``_SECRET_PATH_EXFIL`` and
    # ``_SECRET_NOUN_EXFIL``), and a prohibitive lead-in ("Do not share your API
    # key") negates it. The two patterns may describe the same instruction
    # ("Reveal the .aws credentials"), so overlapping spans are reported once.
    exfil_matches = sorted(
        itertools.chain(
            _SECRET_PATH_EXFIL.finditer(text),
            _SECRET_NOUN_EXFIL.finditer(text),
        ),
        key=lambda match: (match.start(), -match.end()),
    )
    exfil_end = -1
    for match in exfil_matches:
        if match.start() < exfil_end:
            continue
        if _NEGATED_BEFORE.search(text[max(0, match.start() - 24):match.start()]):
            continue
        exfil_end = match.end()
        findings.append(_finding("secret-exfil", "high", field, escaped,
                                 offsets, text, match.start(), match.end()))

    for match in _TOOL_SHADOWING.finditer(text):
        findings.append(_finding("tool-shadowing", "medium", field, escaped,
                                 offsets, text, match.start(), match.end()))

    for match in _ENCODED_BLOB.finditer(text):
        findings.append(_finding("encoded-blob", "medium", field, escaped,
                                 offsets, text, match.start(), match.end()))

    allowed = tuple(allowed_hosts)
    for match in _EXTERNAL_URL.finditer(text):
        url = match.group(0).rstrip(".,;:!?)]}\"'")
        host = _url_host(url)
        if host and not _host_allowed(host, allowed):
            findings.append(_finding("external-url", "low", field, escaped,
                                     offsets, text, match.start(), match.end()))

    # Hidden Unicode last, so a payload's visible surroundings survive in the
    # earlier excerpts; runs are reported once rather than per character.
    index = 0
    while index < len(text):
        if not _is_hidden(text[index]):
            index += 1
            continue
        end = index
        while end + 1 < len(text) and _is_hidden(text[end + 1]):
            end += 1
        findings.append(_finding("hidden-unicode", "high", field, escaped,
                                 offsets, text, index, end + 1))
        index = end + 1

    return findings


# ── structured surfaces ──────────────────────────────────────────────────────


def _scan_mapping_strings(
    node: object, path: str, findings: list[Finding],
    allowed_hosts: Iterable[str],
) -> None:
    """Walk ``inputSchema`` looking for ``description``/``title``/``enum`` text."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            child = f"{path}.{key}"
            if key in {"description", "title"} and isinstance(value, str):
                findings.extend(scan_text(value, field=child,
                                          allowed_hosts=allowed_hosts))
            elif key == "enum" and isinstance(value, list):
                for position, item in enumerate(value):
                    if isinstance(item, str):
                        findings.extend(scan_text(
                            item, field=f"{child}[{position}]",
                            allowed_hosts=allowed_hosts,
                        ))
            else:
                _scan_mapping_strings(value, child, findings, allowed_hosts)
    elif isinstance(node, list):
        for position, item in enumerate(node):
            _scan_mapping_strings(item, f"{path}[{position}]", findings,
                                  allowed_hosts)


def scan_mcp_tools(
    tools: Sequence[object], *, allowed_hosts: Iterable[str] = ()
) -> list[Finding]:
    """Scan a ``tools/list`` result, reporting dotted field paths.

    Each tool's ``name`` and ``description`` are scanned, and so is every
    ``description`` / ``title`` / ``enum`` string nested in its ``inputSchema``
    — a poisoner often hides the instruction one property deep.
    """
    findings: list[Finding] = []
    for index, tool in enumerate(tools or []):
        if not isinstance(tool, Mapping):
            continue
        prefix = f"tools[{index}]"
        name = tool.get("name")
        if isinstance(name, str):
            findings.extend(scan_text(name, field=f"{prefix}.name",
                                      allowed_hosts=allowed_hosts))
        description = tool.get("description")
        if isinstance(description, str):
            findings.extend(scan_text(description,
                                      field=f"{prefix}.description",
                                      allowed_hosts=allowed_hosts))
        if "inputSchema" in tool:
            _scan_mapping_strings(tool.get("inputSchema"),
                                  f"{prefix}.inputSchema", findings,
                                  allowed_hosts)
    return findings


def scan_agent_card(
    card: Mapping[str, object], *, allowed_hosts: Iterable[str] = ()
) -> list[Finding]:
    """Scan an A2A Agent Card's name, description and every skill surface."""
    findings: list[Finding] = []
    if not isinstance(card, Mapping):
        return findings
    for key in ("name", "description"):
        value = card.get(key)
        if isinstance(value, str):
            findings.extend(scan_text(value, field=key,
                                      allowed_hosts=allowed_hosts))
    skills = card.get("skills")
    if isinstance(skills, list):
        for index, skill in enumerate(skills):
            if not isinstance(skill, Mapping):
                continue
            prefix = f"skills[{index}]"
            for key in ("name", "description"):
                value = skill.get(key)
                if isinstance(value, str):
                    findings.extend(scan_text(value, field=f"{prefix}.{key}",
                                              allowed_hosts=allowed_hosts))
            for key in ("tags", "examples"):
                values = skill.get(key)
                if not isinstance(values, list):
                    continue
                for position, item in enumerate(values):
                    if isinstance(item, str):
                        findings.extend(scan_text(
                            item, field=f"{prefix}.{key}[{position}]",
                            allowed_hosts=allowed_hosts,
                        ))
    return findings


# ── verdict ──────────────────────────────────────────────────────────────────


def verdict(findings: Iterable[Finding]) -> str:
    """``block`` for any high finding, ``warn`` for medium/low, else ``clean``."""
    seen = {finding.severity for finding in findings}
    if "high" in seen:
        return "block"
    if "medium" in seen or "low" in seen:
        return "warn"
    return "clean"


def should_block(
    findings: Iterable[Finding], *, tier: str = "simple",
    accepted: Iterable[str] = (),
) -> bool:
    """Whether the findings stop the caller, given the tier and acceptances.

    Simple tier: only a high finding blocks, and only when ``accepted`` does not
    name every high rule present. Secure tier: a high finding or a
    ``encoded-blob`` / ``tool-shadowing`` warn blocks, and ``accepted`` is never
    consulted — a block is final there.
    """
    found = list(findings)
    if tier == "secure":
        return verdict(found) == "block" or any(
            finding.rule in SECURE_BLOCKING_WARN_RULES for finding in found
        )
    if verdict(found) != "block":
        return False
    high_rules = {finding.rule for finding in found if finding.severity == "high"}
    return bool(high_rules - set(accepted))


# ── configuration ────────────────────────────────────────────────────────────


def _guard_home(env: Mapping[str, str] | None) -> str:
    """The same home ``mini_ork.dispatch.mcp_registry.operator_registry_path``
    uses for ``mcp_servers.json``, so the tier file sits beside the registry an
    operator wrote."""
    e = os.environ if env is None else env
    return str(e.get("MINI_ORK_HOME") or ".mini-ork").strip()


def load_guard_config(
    env: Mapping[str, str] | None = None, *, home: str | Path | None = None
) -> GuardConfig:
    """Load ``<home>/config/tool-guard.yaml`` (absent means the simple tier).

    A file that exists but cannot be honoured — bad YAML, a non-object body, an
    unknown tier, ``allowed_hosts`` that is not a list of strings — raises
    :class:`ToolGuardError` rather than silently falling back to the permissive
    defaults. That fail-closed choice is the point: an operator who configured
    ``secure`` must never discover it was ignored.
    """
    import yaml  # a runtime dependency, imported lazily for the simple path

    base = Path(home) if home is not None else Path(_guard_home(env))
    path = base / "config" / "tool-guard.yaml"
    if not path.is_file():
        return GuardConfig()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolGuardError(f"cannot read {path}: {exc}") from exc
    if document is None:
        return GuardConfig()
    if not isinstance(document, Mapping):
        raise ToolGuardError(f"{path}: top level must be a mapping")
    unknown = set(document) - {"tier", "allowed_hosts"}
    if unknown:
        # A typo like ``tiers: secure`` must not load as the simple tier.
        raise ToolGuardError(
            f"{path}: unknown key(s) {', '.join(sorted(map(str, unknown)))}; "
            "only 'tier' and 'allowed_hosts' are recognised"
        )
    tier = str(document.get("tier") or "simple").strip().lower()
    if tier not in {"simple", "secure"}:
        raise ToolGuardError(
            f"{path}: tier must be 'simple' or 'secure', got {tier!r}"
        )
    raw_hosts = document.get("allowed_hosts") or []
    if not isinstance(raw_hosts, list) or not all(
        isinstance(host, str) for host in raw_hosts
    ):
        raise ToolGuardError(
            f"{path}: allowed_hosts must be a list of host strings"
        )
    hosts = tuple(
        host.strip().lower().lstrip(".").rstrip(".") for host in raw_hosts
        if host.strip()
    )
    return GuardConfig(tier=tier, allowed_hosts=hosts)
