"""One token parser for every verification knob.

The verification knobs each used to parse their own tokens, and they disagreed:
``MO_PROBE_VALIDITY=enforce`` (the token the settings catalogue documents)
silently resolved to *off*, while ``MO_SUITE_ADEQUACY=true`` turned a
default-ON audit *off*, and an unknown ``MO_JUDGE_VALIDITY`` token resolved to
*enforce* instead of its default. This module is the single parser those
readers delegate to, so a token means the same thing everywhere.

Two shapes are provided:

* :func:`flag` — a boolean knob (``off`` tokens False, ``on`` tokens True).
* :func:`mode` — a three-valued knob (``off`` / ``shadow`` / ``enforce``).

Comparisons are case-insensitive on the stripped value. An unrecognised token
is never silently flipped: it falls back to the caller's default and prints one
warning to stderr per ``(name, token)`` per process, so a deployment with a typo
in a config file is visible once instead of quietly changing a gate.

Stdlib-only at import time (``sys``), so any module — including the promotion
gate and the recipe verifiers — can import it without a side effect.
"""
from __future__ import annotations

import sys

#: Tokens that mean "disabled".
OFF_TOKENS = frozenset({"0", "off", "false", "no"})
#: Tokens that mean "enabled" (for a flag) or "enforce" (for a mode).
ON_TOKENS = frozenset({"1", "on", "true", "yes", "enforce"})
#: Tokens that mean "shadow" — measure, record, never block.
SHADOW_TOKENS = frozenset({"shadow"})

#: ``(name, normalized_token)`` pairs already warned about, so a misconfigured
#: knob is reported once per process rather than on every read.
_warned: set[tuple[str, str]] = set()


def _normalise(raw: object) -> str:
    """The membership-test form of a raw value: stripped and lowercased."""
    return str(raw).strip().lower()


def _warn(name: str, token: str, default: object) -> None:
    """Print the unrecognised-value warning once per ``(name, token)``."""
    key = (name, token)
    if key in _warned:
        return
    _warned.add(key)
    print(
        f"[knobs] {name}={token} is not a recognised value; using {default}",
        file=sys.stderr,
    )


def flag(name: str, raw: str | None, default: bool) -> bool:
    """Resolve a boolean knob.

    ``None`` or blank returns ``default``. A token in :data:`OFF_TOKENS` is
    False and one in :data:`ON_TOKENS` is True (case-insensitive, stripped).
    Anything else returns ``default`` and warns once per ``(name, token)``.
    """
    if raw is None:
        return default
    token = _normalise(raw)
    if not token:
        return default
    if token in OFF_TOKENS:
        return False
    if token in ON_TOKENS:
        return True
    _warn(name, token, default)
    return default


def mode(name: str, raw: str | None, default: str, *, empty: str | None = None) -> str:
    """Resolve a three-valued knob to ``"off"``, ``"shadow"`` or ``"enforce"``.

    ``None`` returns ``default``. A blank value returns ``empty`` when given,
    else ``default``. A token in :data:`OFF_TOKENS` is ``"off"``, one in
    :data:`SHADOW_TOKENS` is ``"shadow"`` and one in :data:`ON_TOKENS` is
    ``"enforce"`` (case-insensitive, stripped). Anything else returns
    ``default`` and warns once per ``(name, token)``.
    """
    if raw is None:
        return default
    token = _normalise(raw)
    if not token:
        return empty if empty is not None else default
    if token in OFF_TOKENS:
        return "off"
    if token in SHADOW_TOKENS:
        return "shadow"
    if token in ON_TOKENS:
        return "enforce"
    _warn(name, token, default)
    return default
