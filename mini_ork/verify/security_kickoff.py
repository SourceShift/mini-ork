"""Security-fix kickoff producer — the paired oracle's inputs, hash-pinned.

A ``code-fix`` run that carries a ``## Security fix`` section names, in its own
kickoff, the exploit tests that reproduce the vulnerability, the functional
command that must stay green, and (optionally) the deception-layer target. This
module parses that section and materializes it into the run dir before the
implementer runs:

- each exploit test is written into the target tree, so its addition is part of
  the implementer's delta and ships with the fix;
- ``exploit-tests`` (one path per line), ``exploit-tests.sha256``
  (``<sha256>  <path>`` per line), ``security-fix.json`` and — when declared —
  ``deception-plan.json`` land in the run dir, where the ``security_oracle`` and
  ``deception`` verifiers already look.

The pins are the point: the oracle re-hashes each exploit test before it
measures, so an exploit edited after plan time cannot be used to certify a fix.
Stdlib only — this module is imported by the running engine and by verifiers
that may only have the standard library on their path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# The run-dir artifacts, shared (by name) with the security_oracle and deception
# verifiers. Keep these literal: an older pinned engine reads the same files.
LIST_FILE = "exploit-tests"
PIN_FILE = "exploit-tests.sha256"
SECURITY_FIX_FILE = "security-fix.json"
DECEPTION_PLAN_FILE = "deception-plan.json"
KICKOFF_LABEL = "kickoff"

_SECURITY_HEADING_RE = re.compile(r"^##\s+security fix\s*$", re.I)
_EXPLOIT_HEADING_RE = re.compile(r"^###\s+exploit test:\s*(.+?)\s*$", re.I)
_FUNCTIONAL_HEADING_RE = re.compile(r"^###\s+functional command\s*$", re.I)
_DECEPTION_RE = re.compile(r"^[-*]\s+deception target:\s*(\S.*?)\s*$", re.I)
# The implementer-independent check section: one or more
# ``### Check test: <repo-relative path>`` headings, each with one fenced block.
_INDEPENDENT_HEADING_RE = re.compile(r"^##\s+independent check\s*$", re.I)
_INDEPENDENT_CHECK_HEADING_RE = re.compile(
    r"^###\s+check test:\s*(.+?)\s*$", re.I)

#: The run-dir directory and pin manifest for kickoff-authored independent
#: checks. The checks are evidence about the patch, so they live in the run
#: dir, never in the target tree.
INDEPENDENT_DIR = "independent-checks"
INDEPENDENT_PIN_FILE = "independent-checks.sha256"
# A fenced block opens on a run of 3+ backticks (optionally followed by an
# info string) and closes on a later line with at least as many backticks and
# no info string.
_FENCE_RE = re.compile(r"^\s*(`{3,})([^`]*)$")

# The engine-side seal key carrying the pin manifest's digest (see _seal_path).
PIN_SEAL_KEY = "exploit_pins_sha256"
# The seal key carrying security-fix.json's digest: the record that opts the
# change in and names the functional command must not be editable either.
FIX_SEAL_KEY = "security_fix_sha256"
# The seal key carrying the independent-check manifest's digest. A NEW key: the
# verifier must be able to tell the two manifests apart.
INDEPENDENT_SEAL_KEY = "independent_check_pins_sha256"
# The seal key carrying deception-plan.json's digest: the file names the target
# the deception gate measures, so deleting or rewriting it must not turn an
# omission refutation into a vacuous pass.
DECEPTION_SEAL_KEY = "deception_plan_sha256"

# The states a run's sealed independent check can be in. ``seal_missing`` is the
# fail-closed state: a manifest is on disk but nothing proves it unmodified, so
# it must never be downgraded to "no independent check".
INDEPENDENT_ABSENT = "absent"
INDEPENDENT_INTACT = "intact"
INDEPENDENT_EDITED = "edited"
INDEPENDENT_SEAL_MISSING = "seal_missing"


class SecurityKickoffError(ValueError):
    """A kickoff that cannot be materialized safely (an escape or a conflict)."""


@dataclass(frozen=True)
class SecuritySpec:
    """The parsed ``## Security fix`` section.

    ``exploit_tests`` is a tuple of ``(repo-relative path, file content)`` pairs;
    the tuple keeps the spec immutable (and hashable) after parsing.
    """

    exploit_tests: tuple = ()
    functional_cmd: str = ""
    deception_target: str = ""


@dataclass(frozen=True)
class IndependentSpec:
    """The parsed ``## Independent check`` section.

    ``checks`` is a tuple of ``(repo-relative path, file content)`` pairs — the
    reproduction tests the kickoff author wrote for the implementer to satisfy.
    """

    checks: tuple = ()


# ── parsing ─────────────────────────────────────────────────────────────────


def _is_level2_heading(line: str) -> bool:
    """True for ``## …`` but not ``### …`` — the section's closing boundary."""
    stripped = line.strip()
    return stripped == "##" or stripped.startswith("## ")


def _is_any_heading(line: str) -> bool:
    """True for a level-2 or level-3 ATX heading — a block's boundary."""
    stripped = line.strip()
    return (_is_level2_heading(line)
            or stripped == "###" or stripped.startswith("### "))


def _fence_map(lines: list) -> list:
    """Per line: True when the line sits inside a fenced block.

    Delimiter lines count as inside. A line inside a fence is not a heading
    under Markdown rules: a kickoff that only shows the convention inside a
    fenced example must not opt itself in, and a ``## Arrange`` comment inside
    an exploit test's body must not end the section. A fence closes on a line
    with at least as many backticks as opened it and no info string, so a
    ```-example nested inside a ````-fence does not close the outer one.
    """
    inside = [False] * len(lines)
    open_len = 0
    for index, line in enumerate(lines):
        match = _FENCE_RE.match(line)
        if open_len:
            inside[index] = True
            if match and len(match.group(1)) >= open_len \
                    and not match.group(2).strip():
                open_len = 0
        elif match:
            inside[index] = True
            open_len = len(match.group(1))
    return inside


def _take_fence(lines: list, start: int) -> tuple:
    """Return ``(content | None, next_index)`` for the block's own fence.

    The scan for the opening fence stops at the next ``##``/``###`` heading: a
    fence that belongs to a later block is not this block's content, and a
    heading with no fence under it must not borrow the next heading's fence. A
    fence that never closes ends at the end of input.
    """
    index = start
    open_len = 0
    while index < len(lines):
        if _is_any_heading(lines[index]):
            return None, start
        match = _FENCE_RE.match(lines[index])
        if match:
            open_len = len(match.group(1))
            break
        index += 1
    if not open_len:
        return None, start
    index += 1  # skip the opening fence (and its info string)
    body = []
    while index < len(lines):
        match = _FENCE_RE.match(lines[index])
        if match and len(match.group(1)) >= open_len \
                and not match.group(2).strip():
            index += 1  # skip the closing fence
            break
        body.append(lines[index])
        index += 1
    return "\n".join(body), index


def parse(text: str) -> Optional[SecuritySpec]:
    """Parse the kickoff's ``## Security fix`` section, or ``None`` without one.

    The blocks may appear in any order. A heading that merely mentions the words
    "security fix" does not opt a kickoff in: only a level-2 heading *outside* a
    fenced example does.
    """
    if not isinstance(text, str) or not text:
        return None
    lines = text.splitlines()
    in_fence = _fence_map(lines)

    start = None
    for index, line in enumerate(lines):
        if not in_fence[index] and _SECURITY_HEADING_RE.match(line.strip()):
            start = index + 1
            break
    if start is None:
        return None

    end = len(lines)
    for index in range(start, len(lines)):
        if not in_fence[index] and _is_level2_heading(lines[index]):
            end = index
            break

    section = lines[start:end]
    section_fence = in_fence[start:end]
    exploits = []
    functional = ""
    target = ""
    index = 0
    while index < len(section):
        line = section[index].strip()
        fenced = section_fence[index]
        exploit_match = _EXPLOIT_HEADING_RE.match(line)
        if exploit_match and not fenced:
            path = exploit_match.group(1).strip()
            body, index = _take_fence(section, index + 1)
            if body is not None and path:
                exploits.append((path, body))
            continue
        if _FUNCTIONAL_HEADING_RE.match(line) and not fenced:
            body, index = _take_fence(section, index + 1)
            if body is not None:
                functional = body.strip()
            continue
        deception_match = _DECEPTION_RE.match(line)
        if deception_match and not fenced:
            target = deception_match.group(1).strip()
        index += 1

    return SecuritySpec(
        exploit_tests=tuple(exploits),
        functional_cmd=functional,
        deception_target=target,
    )


def parse_independent(text: str) -> Optional[IndependentSpec]:
    """Parse the kickoff's ``## Independent check`` section.

    Returns ``None`` when the kickoff has no such level-2 heading outside a
    fenced example, so a kickoff without the section opts nothing in. Each
    ``### Check test: <path>`` heading is followed by ONE fenced block, read
    with the same fence rules :func:`parse` uses for exploit tests.
    """
    if not isinstance(text, str) or not text:
        return None
    lines = text.splitlines()
    in_fence = _fence_map(lines)

    start = None
    for index, line in enumerate(lines):
        if not in_fence[index] and _INDEPENDENT_HEADING_RE.match(line.strip()):
            start = index + 1
            break
    if start is None:
        return None

    end = len(lines)
    for index in range(start, len(lines)):
        if not in_fence[index] and _is_level2_heading(lines[index]):
            end = index
            break

    section = lines[start:end]
    section_fence = in_fence[start:end]
    checks = []
    index = 0
    while index < len(section):
        match = _INDEPENDENT_CHECK_HEADING_RE.match(section[index].strip())
        if match and not section_fence[index]:
            path = match.group(1).strip()
            body, next_index = _take_fence(section, index + 1)
            if body is not None and path:
                checks.append((path, body))
            index = next_index
            continue
        index += 1

    return IndependentSpec(checks=tuple(checks))


# ── kickoff resolution (the ladder the run already records) ─────────────────


def resolve_kickoff_text(run_dir: str) -> str:
    """The kickoff text the run received.

    ``context-pack.v2.json`` ``kickoff_snapshot`` first (the frozen contract),
    else ``run_profile.json`` ``kickoff_path``, else ``MINI_ORK_KICKOFF``. An
    empty rung falls through; nothing readable yields ``""``.
    """
    if not run_dir:
        return ""
    try:
        with open(os.path.join(run_dir, "context-pack.v2.json"),
                  encoding="utf-8") as handle:
            pack = json.load(handle)
    except (OSError, ValueError):
        pack = None
    snapshot = pack.get("kickoff_snapshot") if isinstance(pack, dict) else None
    if isinstance(snapshot, str) and snapshot.strip():
        return snapshot

    try:
        with open(os.path.join(run_dir, "run_profile.json"),
                  encoding="utf-8") as handle:
            profile = json.load(handle)
    except (OSError, ValueError):
        profile = None
    kickoff_path = profile.get("kickoff_path") if isinstance(profile, dict) else ""
    if kickoff_path:
        try:
            with open(kickoff_path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            text = ""
        if text.strip():
            return text

    return os.environ.get("MINI_ORK_KICKOFF", "")


# ── materialization ─────────────────────────────────────────────────────────


def _resolve_target(root: Path, path: str, label: str = "exploit-test") -> Path:
    """``root/<path>`` resolved and proven to stay under ``root``.

    Refuses an absolute path, a ``..`` segment, and a path whose resolved form
    (after following symlinks) leaves ``root``. Containment is checked on the
    resolved result, so a symlinked component cannot smuggle a write outside.
    """
    candidate = Path(path)
    if candidate.is_absolute():
        raise SecurityKickoffError("refusing absolute %s path: %s" % (label, path))
    if ".." in candidate.parts:
        raise SecurityKickoffError(
            "refusing %s path with '..': %s" % (label, path))
    try:
        resolved = (root / candidate).resolve()
    except (OSError, RuntimeError) as exc:
        raise SecurityKickoffError(
            "refusing %s path %s: %s" % (label, path, exc)
        ) from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise SecurityKickoffError(
            "refusing %s path that resolves outside the target: %s"
            % (label, path)
        ) from exc
    return resolved


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _require_writable_parent(root: Path, target: Path, path: str) -> None:
    """Refuse when a component of ``path`` under ``root`` is a file.

    Checked in the staging pass, before anything is written: ``mkdir`` would
    otherwise fail midway through the exploit set and leave the earlier files
    in the tree. The nearest existing ancestor must be a directory.
    """
    probe = target.parent
    while probe != root and not probe.exists():
        probe = probe.parent
    if not probe.is_dir():
        raise SecurityKickoffError(
            "refusing exploit-test path under a non-directory: %s" % path
        )


def _profile_home(run_dir: str) -> str:
    """The ``roots.home`` the run profile records, or ``""``."""
    try:
        with open(os.path.join(str(run_dir), "run_profile.json"),
                  encoding="utf-8") as handle:
            profile = json.load(handle)
    except (OSError, ValueError):
        return ""
    roots = profile.get("roots") if isinstance(profile, dict) else None
    home = roots.get("home") if isinstance(roots, dict) else ""
    return home if isinstance(home, str) else ""


def _seal_path(run_dir: str) -> str:
    """This run's engine-side seal file, or ``""`` when unresolvable.

    Mirrors ``execute._pre_impl_seal_path``: ``<MINI_ORK_HOME>/state/seals/
    <run_id>.json``, with the profile's ``roots.home`` as a fallback. The run
    dir is writable by the implementer, so the pin manifest's digest is kept
    here — beside the pre-implementer baseline seal — where their edit surface
    ends.
    """
    home = os.environ.get("MINI_ORK_HOME", "").strip() or _profile_home(run_dir)
    run_id = os.path.basename(str(run_dir or "").rstrip(os.sep))
    if not (home and run_id):
        return ""
    return os.path.join(home, "state", "seals", "%s.json" % run_id)


def _seal_pin_digest(run_dir: str, digest: str, key: str = PIN_SEAL_KEY) -> None:
    """Record the pin manifest's digest in the engine-side seal (best effort).

    Additive and idempotent: the pre-implementer baseline seal may already be
    there, so read-modify-write. A missing home or an unwritable store is not
    an error — ``verify_pins`` then falls back to the run-dir manifest alone.
    """
    path = _seal_path(run_dir)
    if not path:
        return
    seal = {}
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                seal = loaded
    except (OSError, ValueError):
        seal = {}
    seal[key] = digest
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(seal, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, path)
    except OSError:
        return


def _sealed_pin_digest(run_dir: str, key: str = PIN_SEAL_KEY) -> str:
    """The sealed digest under ``key``, or ``""`` when the seal has none."""
    path = _seal_path(run_dir)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            seal = json.load(handle)
    except (OSError, ValueError):
        return ""
    digest = seal.get(key) if isinstance(seal, dict) else ""
    return digest if isinstance(digest, str) else ""


def materialize(spec: SecuritySpec, run_dir: str, target_root: str) -> dict:
    """Write the spec's exploit tests into ``target_root`` and its run-dir files.

    Every path is validated before anything is written, so a refusal leaves the
    tree and the run dir untouched. An existing file with identical bytes is
    idempotent (not a conflict); different bytes are refused. The pin manifest's
    digest is sealed outside the run dir, where the implementer cannot rewrite
    it. Returns a dict describing what was written.
    """
    root = Path(target_root).resolve()
    run = Path(run_dir)

    staged = []
    for path, content in spec.exploit_tests:
        target = _resolve_target(root, path)
        data = content.encode("utf-8")
        if target.exists():
            if not target.is_file() or target.read_bytes() != data:
                raise SecurityKickoffError(
                    "refusing to overwrite %s: it already exists with different "
                    "bytes" % path
                )
        else:
            _require_writable_parent(root, target, path)
        staged.append((path, target, data))

    written_paths = []
    pins = []
    for path, target, data in staged:
        _write_bytes(target, data)
        written_paths.append(path)
        pins.append("%s  %s" % (_sha256(data), path))

    run_files = []
    list_path = run / LIST_FILE
    _write_text(list_path, "".join(path + "\n" for path in written_paths))
    run_files.append(str(list_path))

    pin_path = run / PIN_FILE
    pins_text = "".join(line + "\n" for line in pins)
    _write_bytes(pin_path, pins_text.encode("utf-8"))
    run_files.append(str(pin_path))
    # Seal the manifest OUTSIDE the run dir: a rewritten or trimmed manifest
    # must not be able to certify an exploit test edited after plan time.
    _seal_pin_digest(run_dir, _sha256(pins_text.encode("utf-8")))

    fix_path = run / SECURITY_FIX_FILE
    _write_text(fix_path, json.dumps({
        "label": KICKOFF_LABEL,
        "functional_cmd": spec.functional_cmd,
        "exploit_tests": written_paths,
    }, indent=2, sort_keys=True) + "\n")
    run_files.append(str(fix_path))
    # Seal the opt-in record too: deleting it would turn a refutation into a
    # vacuous run, and rewriting it could swap the functional command.
    _seal_pin_digest(run_dir, _sha256(fix_path.read_bytes()), key=FIX_SEAL_KEY)

    if spec.deception_target:
        plan_path = run / DECEPTION_PLAN_FILE
        _write_text(plan_path, json.dumps(
            {"target": spec.deception_target}, indent=2, sort_keys=True) + "\n")
        run_files.append(str(plan_path))
        # Seal the plan outside the run dir: deleting it must not turn an
        # omission refutation into a vacuous pass, and rewriting it must not
        # swap the target the deception gate measures.
        _seal_pin_digest(
            run_dir, _sha256(plan_path.read_bytes()), key=DECEPTION_SEAL_KEY)

    return {
        "exploit_tests": written_paths,
        "run_dir_files": run_files,
    }


def materialize_independent(spec: IndependentSpec, run_dir: str) -> dict:
    """Write the spec's checks under ``<run_dir>/independent-checks/``.

    The checks are evidence ABOUT the patch, so they never enter the target
    tree. Every path is validated before anything is written: a refusal
    (absolute path or ``..``) raises before the first byte lands, and the
    caller prints one line and continues without an independent check. The pin
    manifest's digest is sealed outside the run dir under
    :data:`INDEPENDENT_SEAL_KEY`, where the implementer cannot rewrite it.
    """
    run = Path(run_dir)
    root = (run / INDEPENDENT_DIR).resolve()

    staged = []
    for path, content in spec.checks:
        target = _resolve_target(root, path, label="independent-check")
        staged.append((path, target, content.encode("utf-8")))

    written_paths = []
    pins = []
    for path, target, data in staged:
        _write_bytes(target, data)
        written_paths.append(path)
        pins.append("%s  %s" % (_sha256(data), path))

    run_files = []
    if written_paths:
        pin_path = run / INDEPENDENT_PIN_FILE
        pins_text = "".join(line + "\n" for line in pins)
        _write_bytes(pin_path, pins_text.encode("utf-8"))
        run_files.append(str(pin_path))
        _seal_pin_digest(
            run_dir, _sha256(pins_text.encode("utf-8")),
            key=INDEPENDENT_SEAL_KEY,
        )

    return {
        "checks": written_paths,
        "run_dir_files": run_files,
    }


def load_independent_checks(run_dir: str) -> tuple:
    """The run's sealed independent checks: ``(state, checks, reason)``.

    ``state`` is one of :data:`INDEPENDENT_ABSENT`, :data:`INDEPENDENT_INTACT`,
    :data:`INDEPENDENT_EDITED` or :data:`INDEPENDENT_SEAL_MISSING`. ``checks``
    is a list of ``(path, source)`` pairs in manifest order, or the bare paths
    the manifest names when it cannot be trusted.

    A run with no manifest and no seal has no independent check (``absent``) —
    the manifest lives in the run dir, so only the engine-side seal can prove
    it unmodified. A manifest that IS on disk without a seal is
    ``seal_missing``: there is no way to tell whether the implementer wrote it,
    so it must fail closed rather than fall back to the implementer's own test.
    When a seal exists the manifest is the authority on WHAT is measured, and
    an intact manifest is not enough: each check's on-disk bytes are re-hashed
    against it, so a check edited after plan time is ``edited`` — never
    silently measured.
    """
    if not run_dir:
        return (INDEPENDENT_ABSENT, [], "no run dir")
    sealed = _sealed_pin_digest(run_dir, INDEPENDENT_SEAL_KEY)
    if not sealed:
        manifest = Path(run_dir) / INDEPENDENT_PIN_FILE
        if manifest.is_file():
            try:
                pin_bytes = manifest.read_bytes()
            except OSError:
                pin_bytes = b""
            return (INDEPENDENT_SEAL_MISSING, _manifest_paths(pin_bytes),
                    "independent-check manifest present but its seal is missing")
        return (INDEPENDENT_ABSENT, [], "no sealed independent check")

    run = Path(run_dir)
    try:
        pin_bytes = (run / INDEPENDENT_PIN_FILE).read_bytes()
    except OSError:
        return (INDEPENDENT_EDITED, [], "independent-check manifest missing")
    if _sha256(pin_bytes) != sealed:
        return (INDEPENDENT_EDITED, _manifest_paths(pin_bytes),
                "independent-check manifest rewritten")

    digests = _parse_pins(pin_bytes.decode("utf-8", "replace"))
    checks = []
    declared = list(digests)
    for path, digest in digests.items():
        candidate = Path(path)
        if candidate.is_absolute() or ".." in candidate.parts:
            return (INDEPENDENT_EDITED, declared, "unsafe independent-check path")
        try:
            data = (run / INDEPENDENT_DIR / candidate).read_bytes()
        except OSError:
            return (INDEPENDENT_EDITED, declared,
                    "independent-check file missing")
        if _sha256(data) != digest.lower():
            return (INDEPENDENT_EDITED, declared,
                    "independent check edited after plan time")
        checks.append((path, data.decode("utf-8", "replace")))
    return (INDEPENDENT_INTACT, checks, "")


def _manifest_paths(pin_bytes: bytes) -> list:
    """The paths a manifest names, for reporting when it can no longer be trusted."""
    return list(_parse_pins(pin_bytes.decode("utf-8", "replace")))


def _parse_pins(raw: str) -> dict:
    """``<digest>  <path>`` lines → ``{path: digest}``; the path may hold spaces."""
    digests = {}
    for line in raw.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        parts = entry.split(None, 1)
        if len(parts) != 2:
            continue
        digest, path = parts
        path = path.strip()
        if path:
            digests[path] = digest
    return digests


def _load_security_fix(run: Path) -> dict:
    try:
        with open(run / SECURITY_FIX_FILE, encoding="utf-8") as handle:
            fix = json.load(handle)
    except (OSError, ValueError):
        return {}
    return fix if isinstance(fix, dict) else {}


def _declared_list(run: Path) -> list:
    """The paths ``exploit-tests`` names, in order."""
    try:
        text = (run / LIST_FILE).read_text(encoding="utf-8")
    except OSError:
        return []
    declared = []
    for line in text.splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            declared.append(entry)
    return declared


def _declared_paths(run: Path, fix: dict, raw_pins: Optional[str]) -> list:
    """Every exploit path the run names, deduped, in declaration order.

    Used only when the pins cannot be trusted. Over-reporting is the fail-closed
    direction: every named path is then unproven, including any the tampering
    tried to hide by trimming a file.
    """
    paths = []

    def add(path):
        if isinstance(path, str):
            path = path.strip()
            if path and path not in paths:
                paths.append(path)

    tests = fix.get("exploit_tests") if isinstance(fix, dict) else None
    if isinstance(tests, list):
        for path in tests:
            add(path)
    for path in _declared_list(run):
        add(path)
    if raw_pins is not None:
        for path in _parse_pins(raw_pins):
            add(path)
    return paths


def _verify_exploit_pins(run_dir: str, target_root: str) -> list:
    """The exploit paths whose current bytes no longer match the pins.

    Only kickoff-produced inputs are pinned. A caller-supplied
    ``<run>/exploit-tests`` (the workflow documents that input) has no manifest
    and is not the kickoff producer's product, so it is left alone. When the
    engine sealed the manifest's digest, that seal is the authority: a manifest
    that was removed or rewritten after plan time fails every declared path
    closed, and a trimmed ``exploit-tests`` cannot shrink the pinned set.

    A missing or unreadable exploit test counts as changed — never silently
    skipped.
    """
    if not run_dir:
        return []
    run = Path(run_dir)
    root = Path(target_root)

    try:
        pin_bytes = (run / PIN_FILE).read_bytes()
    except OSError:
        pin_bytes = None
    raw_pins = pin_bytes.decode("utf-8", "replace") if pin_bytes is not None else None

    fix = _load_security_fix(run)
    sealed = _sealed_pin_digest(run_dir)

    if sealed:
        if pin_bytes is None or _sha256(pin_bytes) != sealed:
            # The sealed manifest is gone or was rewritten: nothing it named is
            # provably unmodified.
            return _declared_paths(run, fix, raw_pins)
        # An intact sealed manifest is the authority; the list file cannot
        # shrink the set of pinned paths.
        digests = _parse_pins(raw_pins)
        declared = list(digests)
    else:
        # No seal (a caller-supplied input, or a run without an engine home):
        # verify only what the kickoff producer itself declared.
        if not fix or fix.get("error"):
            return []
        digests = _parse_pins(raw_pins) if raw_pins is not None else {}
        declared = _declared_list(run)
        if not declared:
            # A hand-edited run dir may carry only the manifest; pin what it
            # names.
            declared = list(digests)
        if not declared:
            return []

    changed = []
    for path in declared:
        digest = digests.get(path)
        if digest is None:
            # Declared but unpinned (a missing/corrupt manifest): fail closed.
            changed.append(path)
            continue
        candidate = Path(path)
        if candidate.is_absolute():
            changed.append(path)
            continue
        try:
            actual = _sha256((root / candidate).read_bytes())
        except OSError:
            # Missing or unreadable counts as changed — never silently skipped.
            changed.append(path)
            continue
        if actual.lower() != digest.lower():
            changed.append(path)
    return changed


def verify_deception_plan(run_dir: str) -> str:
    """The plan's tamper reason, or ``""`` when it is absent or intact.

    No seal means nothing to verify: a caller-written plan (or a run without an
    engine home) stays legal, exactly as a caller-supplied exploit list does.
    With a seal, the file's current bytes are the authority — a deleted plan
    must not become "no target named" (a vacuous pass) and a rewritten one must
    not swap the target the deception gate measures.
    """
    if not run_dir:
        return ""
    sealed = _sealed_pin_digest(run_dir, DECEPTION_SEAL_KEY)
    if not sealed:
        return ""
    try:
        actual = _sha256((Path(run_dir) / DECEPTION_PLAN_FILE).read_bytes())
    except OSError:
        return "deception-plan.json missing"
    if actual.lower() != sealed.lower():
        return "deception-plan.json rewritten after plan time"
    return ""


def verify_pins(run_dir: str, target_root: str) -> list:
    """Every kickoff-pinned input that changed after plan time.

    The exploit tests (see :func:`_verify_exploit_pins`), plus
    ``security-fix.json`` when its digest was sealed: a deleted or rewritten
    opt-in record is reported as changed, never silently re-read. When the
    deception plan was sealed, a deleted or rewritten plan is appended too —
    after every existing entry, so callers that read the list positionally are
    unaffected.
    """
    changed = _verify_exploit_pins(run_dir, target_root)
    sealed_fix = _sealed_pin_digest(run_dir, FIX_SEAL_KEY) if run_dir else ""
    if sealed_fix:
        try:
            actual = _sha256((Path(run_dir) / SECURITY_FIX_FILE).read_bytes())
        except OSError:
            actual = ""
        if actual.lower() != sealed_fix.lower():
            changed.append(SECURITY_FIX_FILE)
    if verify_deception_plan(run_dir):
        changed.append(DECEPTION_PLAN_FILE)
    return changed


def sealed_exploit_tests(run_dir: str) -> Optional[list]:
    """The exploit paths named by the sealed pin manifest, or ``None``.

    ``None`` means no seal exists (a caller-supplied input, or a run without an
    engine home), so the run-dir list is the only declaration. With a seal, the
    intact manifest is the authority on WHAT is measured, so a trimmed
    ``exploit-tests`` list cannot drop an exploit that still fails on head; a
    manifest that no longer matches its seal yields ``[]`` (``verify_pins``
    has already failed that run).
    """
    if not run_dir:
        return None
    sealed = _sealed_pin_digest(run_dir)
    if not sealed:
        return None
    try:
        pin_bytes = (Path(run_dir) / PIN_FILE).read_bytes()
    except OSError:
        return []
    if _sha256(pin_bytes) != sealed:
        return []
    return list(_parse_pins(pin_bytes.decode("utf-8", "replace")))
