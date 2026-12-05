"""Reviewer-input narrative control (VF-K14).

An execution-free judge leans on the implementer's own free-text self-
assessment (``rationale`` / ``notes`` / ``confidence``) when it is handed the
summary verbatim; R2E-Gym measured that removing those "thoughts" dropped a
judge's resolve rate by ~5 points. This module gives the reviewer the *facts*
of the implementer summary only, behind an opt-in knob, and records which
mode each review ran under so the two can be compared.

``MO_REVIEWER_NARRATIVE`` selects the mode:

* unset / anything other than a truthy value — ``full`` (today's behaviour)
* ``facts`` / ``1`` / ``on`` / ``true`` (case-insensitive) — redact the
  self-assessment, keeping :data:`FACT_KEYS`.

Standard library only.
"""
from __future__ import annotations

import json
import os
import time

MODE_ENV = "MO_REVIEWER_NARRATIVE"  # full (default) | facts
# ``implementation_log`` is deliberately absent: it is a PATH to the
# implementer's own narrative log, i.e. the self-assessment route facts mode
# exists to withhold. Every other engine-written fact of the summary stays.
FACT_KEYS = ("files_changed", "touched_files", "worktree_path",
             "scope_violations", "skipped_steps", "status",
             "ready_for_tier1", "tests_added", "commands_run")
MODE_FILE = "reviewer-inputs-mode.json"

_TRUTHY = {"facts", "1", "on", "true"}


def mode(environ=None) -> str:
    """Return ``"facts"`` only for facts/1/on/true; ``"full"`` otherwise."""
    source = os.environ if environ is None else environ
    value = str(source.get(MODE_ENV, "") or "").strip().lower()
    return "facts" if value in _TRUTHY else "full"


def facts_only(summary: dict) -> dict:
    """Keep the fact keys present in ``summary`` (in FACT_KEYS order).

    Adds ``"_redacted"`` — the sorted list of the keys that were dropped.
    """
    out: dict = {}
    for key in FACT_KEYS:
        if key in summary:
            out[key] = summary[key]
    dropped = [key for key in summary if key not in FACT_KEYS]
    out["_redacted"] = sorted(dropped)
    return out


def render_summary(path: str, mode_name: str) -> str | None:
    """Render the summary for the reviewer.

    ``full`` → ``None`` (the caller keeps today's verbatim section).
    ``facts`` → indented JSON of :func:`facts_only`, or ``None`` when the file
    is unreadable or does not hold a JSON object (the caller falls back to the
    verbatim section rather than blanking the reviewer inputs).
    """
    if mode_name != "facts":
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        # None is the documented sentinel: fall back to the verbatim section.
        return None
    if not isinstance(data, dict):
        return None
    return json.dumps(facts_only(data), indent=2)


def record_mode(run_dir: str, mode_name: str, redacted: list[str]) -> None:
    """Record the mode each review ran under; never raises."""
    try:
        payload = {"mode": mode_name, "redacted": list(redacted), "ts": time.time()}
        path = os.path.join(run_dir, MODE_FILE)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
    except Exception:  # fallback-guard: allow: run bookkeeping must never take the run down
        return None
