"""Compute a retry hint for a failed run.

The hint answers two questions for the operator:

  * Can the run be retried cheaply?
  * If yes — what must change first?

The classification is intentionally fail-soft. Every disk/DB read is guarded
so a half-written run dir, a missing recipe, a missing schema, a banner line
in front of a verifier JSON, or a missing ``node_attempts`` row all return
``None`` or fall through to the next case. The module never raises for a
missing input — only for an actual bug.

The classifier (first match wins) lives in :func:`compute`; the case list is
enumerated in the comment block above each branch. The cache
wrapper :func:`load_or_compute` writes ``<run_dir>/retry-hint.json`` only
when ``write=True`` and the cache is older than every file the hint reads,
so a fresh verifier JSON automatically invalidates the cached hint.

The hint is a contract the parallel ``recover --strategy verify`` run reads.
Keep the keys exactly as documented — see ``kickoffs/auto/retry-hint.md``.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mini_ork import run_status as _run_status
from mini_ork.learning.failure_classifier import (
    PROVIDER_LIMIT,
    auto_recoverable,
    recovery_policy,
)
from mini_ork.recipes_catalog import find_recipe
from mini_ork.verify.levels import read_single_verifier_payload, read_verifier_payload
from mini_ork.web.db import db_for

# Bump whenever the classifier's *rule set* changes: a cached hint at an older
# version was produced by different rules and may say "strategy: none" for a run
# the current rules classify as retryable. The cache read rejects a version
# mismatch outright, so a poisoned ``retry-hint.json`` self-heals on upgrade —
# the on-disk mtimes cannot catch a hint written AFTER the artefact that would
# have changed it (the live case: ``recover`` wrote a strategy-none hint after
# the run's abstain ``verdict.json``).
#
# v2 (2026-10-08): the withheld-publish branch (case 1.5) — a run whose publisher
# abstained with no failing node is retryable ``verify``, not unclassified.
# v3 (2026-10-08): the interrupted branch (case 1.6) — a node that started and
# never ended is retryable ``resume`` from that node, not unclassified.
# v4 (2026-10-12): three branches for the run that died *before* any node ran —
# ``stopped`` (case 1.7, the operator killed it), ``not-started`` (case 3.6, a
# plan with no execution), and a wider verifier-reason read that also consults
# ``missing``/``failures`` (a structured verifier's failure was reaching case 5
# as "cause not classified" while its own artefact held the exact list).
# v5 (2026-10-16): read ``verifier_<stem>.json`` by name when its payload carries
# no ``verifier`` field — the same symptom as v4 one layer down, and the reason a
# spec-driven-delivery run whose ``gates-materialize`` verifier wrote
# ``pass: false`` still reached case 5 as "Failed at ?". Retires the case-5
# caches those runs are holding.
# v6 (2026-12-22): the blocked branch (case 1.75) — an implementer that stopped at
# a wall and wrote why is a ``person`` action, not "cause not classified".
HINT_VERSION = 6
CACHE_FILENAME = "retry-hint.json"

# needs_change kinds whose retry needs no change: re-running the step IS the fix.
# An ``interrupted`` run (case 1.6) stopped mid-node; a ``not-started`` run
# (case 3.6) never entered a node. The hint's own command
# (``mini-ork recover <run> --strategy resume``) resumes either, so the gates
# must not demand ``--ack-change``/``--force`` for them.
NO_CHANGE_KINDS = frozenset({"interrupted", "not-started"})

# Finish reasons that end a node without failing it — the same set
# ``acp/task_state._TERMINAL_OK_FINISH`` uses (kept local: this module imports
# ``task_state`` lazily).
_TERMINAL_OK_FINISH = ("done", "skipped", "abstain", "levels_unverified")

# Reviewer/eval/judge verdicts that mean "the change was wrong".
_RETRY_VERDICTS = ("needs_revision", "reject", "fail")

# The publisher's own abstain signals. When one of these is the publisher's
# LATEST ``node_end``, the withheld publish — not any other node — is the run's
# real last word, so case 5 names the publisher (``_last_unfinished_node``).
_ABSTAIN_FINISH = ("publish_abstain", "levels_unverified", "abstain")

# Tokens that mean the provider rejected the call on credentials grounds.
# The bare "401"/"403" digits live in a separate regex pass (see ``_looks_like_http_auth``)
# because implementation logs routinely contain ``tokens_in=14012`` or ``cost=$0.21`` —
# a substring ``in`` check would false-positive on every cost line. The word tokens
# below are precise enough to be left as ``in`` matches.
_AUTH_TOKENS = ("credential", "api key", "api_key", "unauthor")

# HTTP status code digits are only auth when they sit near an HTTP/auth context word.
_HTTP_AUTH_DIGITS = re.compile(r"\b(401|403)\b")
_HTTP_AUTH_CONTEXT = re.compile(
    r"(status|http|unauthori[sz]ed|forbidden)", re.IGNORECASE,
)
# How close a digit match must be to a context word to count as auth.
_HTTP_AUTH_PROXIMITY = 30

# Tokens in a verifier reason that mean "this isn't a code problem, the
# environment can't reach what it needs".
_UNREACH_TOKENS = ("unreachable", "not set", "missing", "precondition")

# Tokens that surface a useful hint in the implementer log.
_NOTE_TOKENS = ("precondition", "must be restarted", "export", "not set", "env")

_VERDICT_RE = re.compile(r'"verdict"\s*:\s*"([^"]+)"')

# Legacy lane-failure detection: a pre-0021 (or pre-fix) run wrote NULL
# ``error_category``, but the provider's 429 still lives in an
# ``agent-*.live.jsonl`` / ``impl-*.log``. The 429 mark is either the
# claude-code result field ``"api_error_status":429`` or the parenthesised
# ``(429)`` the provider's own error text prints.
_LEGACY_429_RE = re.compile(r'"api_error_status"\s*:\s*429|\(429\)')
_LEGACY_QUOTA_RE = re.compile(
    r"usage limit|token plan|purchase credits|out of credits|credit balance"
    r"|insufficient balance|exceeded your current quota|billing",
    re.IGNORECASE,
)


def _hint_path(home: Path, run_id: str) -> Path:
    return home / "runs" / run_id / CACHE_FILENAME


# Terminal-failed run statuses. A non-terminal status (executing, queued, …) means
# the run is still in flight or has been relaunched — a cached hint from the prior
# failed attempt would mislead the operator, so ``load_or_compute`` returns ``None``.
_TERMINAL_FAILED = tuple(sorted(_run_status.UNSUCCESSFUL))


def _current_run_status(home: Path, run_id: str) -> str:
    """The run's current ``task_runs.status`` — empty string when the DB is missing
    or the row is absent. Fail-soft: a missing DB or schema drift is NOT an error.
    """
    try:
        db = db_for(home)
    except Exception:  # noqa: BLE001
        return ""
    try:
        if not db.has_table("task_runs"):
            return ""
        rows = db.rows("SELECT status FROM task_runs WHERE id = ? LIMIT 1", (run_id,))
    except Exception:  # noqa: BLE001
        return ""
    if not rows:
        return ""
    return str(rows[0].get("status") or "")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_notes(home: Path, run_id: str) -> str:
    """The run's ``task_runs.notes`` — the ``'; '``-separated operator log.

    ``fleet.run_card`` does not project ``notes``, and the two markers that
    distinguish "died at birth" from a real failure — the reaper's
    ``reaped: dispather pid N gone`` and the operator's ``killed-by-user`` —
    live only there. Empty string when the DB, table or row is unavailable
    (fail-soft, like every other read in this module).
    """
    try:
        db = db_for(home)
        if not db.has_table("task_runs"):
            return ""
        rows = db.rows("SELECT notes FROM task_runs WHERE id = ? LIMIT 1", (run_id,))
    except Exception:  # noqa: BLE001 — missing DB/schema: never raise
        return ""
    if not rows:
        return ""
    return str(rows[0].get("notes") or "")


def _run_card(home: Path, run_id: str) -> dict[str, Any] | None:
    """The run's card dict, or ``None`` when the run is not in the fleet."""
    try:
        from mini_ork.acp import fleet
    except Exception:  # noqa: BLE001 — fleet is optional; never block the hint
        return None
    try:
        card = fleet.run_card(home, run_id)
    except Exception:  # noqa: BLE001 — one bad row must not blank the hint
        return None
    return card if isinstance(card, dict) else None


def _recipe_workflow(home: Path, recipe: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(nodes, edges)`` from ``<recipe>/workflow.yaml``. ``([], [])`` on miss."""
    if not recipe:
        return [], []
    info = find_recipe(recipe, home)
    if info is None:
        return [], []
    path = info.path / "workflow.yaml"
    try:
        import yaml
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ImportError, TypeError, ValueError):
        return [], []
    nodes = [n for n in (wf or {}).get("nodes") or [] if isinstance(n, dict) and n.get("name")]
    edges = [e for e in (wf or {}).get("edges") or [] if isinstance(e, dict)]
    return nodes, edges


def _topo_order(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[str]:
    """Node names in workflow topo order — longest ``depends_on`` chain first.

    Control-flow edges (``escalates_to`` and ``retries``) do not contribute to
    the depth — they are sibling/loop signals, not real ordering constraints.
    Skipping ``retries`` is what protects the walker from a cycle in recipes
    that carry real ``edge_type: retries`` edges (e.g. ``prompt-graph-loop``).
    A visited set on the depth walker is the belt-and-braces guard: any cycle
    that survives the edge filter (e.g. a depends_on loop) cannot recurse.
    """
    names = [str(n.get("name")) for n in nodes if n.get("name")]
    known = set(names)
    preds: dict[str, set[str]] = {n: set() for n in names}
    _CONTROL_FLOW_EDGE_TYPES = ("escalates_to", "retries")
    for e in edges:
        src, dst = str(e.get("from") or ""), str(e.get("to") or "")
        if src in known and dst in known and src != dst:
            if str(e.get("edge_type") or "") in _CONTROL_FLOW_EDGE_TYPES:
                # Control-flow edges are not ordering constraints — they are
                # either a sibling escalation or a retry loop. Either way,
                # they do not delay the target.
                continue
            preds.setdefault(dst, set()).add(src)
    for n in nodes:
        deps = n.get("depends_on")
        if isinstance(deps, list):
            preds.setdefault(str(n.get("name")), set()).update(
                str(d) for d in deps if d in known
            )
    depth: dict[str, int] = {}
    visiting: set[str] = set()

    def d(name: str) -> int:
        if name in depth:
            return depth[name]
        # Cycle guard — a leftover depends_on cycle (or any other loop) must
        # never recurse, even after the edge filter dropped control-flow.
        if name in visiting:
            return 0
        visiting.add(name)
        try:
            ps = preds.get(name) or set()
            depth[name] = 0 if not ps else 1 + max(d(p) for p in ps)
            return depth[name]
        finally:
            visiting.discard(name)

    for n in names:
        d(n)
    return sorted(names, key=lambda n: depth[n])


def _node_artifacts(run_dir: Path, node_name: str,
                    wf_node: dict[str, Any]) -> dict[str, Any]:
    """Read the run's verdict artefacts for one node.

    Returns ``{"verifier": <payload>}`` and/or ``{"review": {verdict, text}}``
    when present. The keys are absent (not ``None``) when the artefact is
    missing — callers gate on ``"verifier" in artifacts``.
    """
    out: dict[str, Any] = {}
    verifier_ref = wf_node.get("verifier_ref") if isinstance(wf_node, dict) else None
    if verifier_ref:
        stem = Path(str(verifier_ref)).stem
    else:
        stem = node_name.replace("_", "-")
    vp = run_dir / f"verifier_{stem}.json"
    if vp.is_file():
        payload = read_verifier_payload(str(vp), stem)
        if not isinstance(payload, dict):
            # The name-matched read finds nothing for the 60 of 117 verifier
            # scripts whose payload carries no ``verifier`` field — so on those
            # recipes this node looked like it had no verdict, ``_first_failed_node``
            # named nothing, and the run page told the operator "Failed at ?"
            # about a verifier that plainly wrote ``pass: false``.
            payload = read_single_verifier_payload(str(vp))
        if isinstance(payload, dict):
            out["verifier"] = payload
    rp = run_dir / f"review-{node_name}.json"
    if rp.is_file():
        try:
            text = rp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        m = _VERDICT_RE.search(text)
        if m:
            out["review"] = {"verdict": m.group(1), "text": text}
    return out


def _verifier_failed(payload: dict[str, Any]) -> bool:
    from mini_ork.verify import levels as _levels  # noqa: PLC0415

    if _levels.abstain_kind(payload):
        # The verifier could not run its tool, so this is not a verdict about the
        # code: never name this node as the one to send back for repair
        # (§failure_kind, audit 2026-10-11).
        return False
    if payload.get("pass") is False:
        return True
    return str(payload.get("status") or "").upper() in ("UNVERIFIED", "REFUTED", "FAIL")


def _verifier_passed(payload: dict[str, Any]) -> bool:
    if payload.get("pass") is True:
        return True
    return str(payload.get("status") or "").upper() in ("PROVEN", "NA")


def _review_failed(review: dict[str, Any]) -> bool:
    return str(review.get("verdict") or "").lower() in _RETRY_VERDICTS


def _first_failed_node(run_dir: Path, nodes: list[dict[str, Any]],
                       edges: list[dict[str, Any]]
                       ) -> tuple[str | None, dict[str, Any]]:
    """First node in workflow topo order whose run artefact says it failed.

    ``nodes``/``edges`` come from the caller so a run whose recipe cannot be
    resolved (a per-run synthesised recipe, a deleted engine worktree) can pass
    the node names recovered from ``run_events`` instead.
    """
    order = _topo_order(nodes, edges)
    name_to_node = {str(n.get("name")): n for n in nodes if n.get("name")}
    for name in order:
        wf_node = name_to_node.get(name, {})
        arts = _node_artifacts(run_dir, name, wf_node)
        verifier = arts.get("verifier") if isinstance(arts.get("verifier"), dict) else None
        review = arts.get("review") if isinstance(arts.get("review"), dict) else None
        if isinstance(verifier, dict) and _verifier_failed(verifier):
            return name, arts
        if isinstance(review, dict) and _review_failed(review):
            return name, arts
    return None, {}


def _failed_review(run_dir: Path, nodes: list[dict[str, Any]],
                   edges: list[dict[str, Any]]
                   ) -> tuple[str | None, dict[str, Any] | None]:
    """The first reviewer/judge (topo order) whose verdict asks for a revision."""
    name_to_node = {str(n.get("name")): n for n in nodes if n.get("name")}
    for name in _topo_order(nodes, edges):
        review = _node_artifacts(run_dir, name, name_to_node.get(name, {})).get("review")
        if isinstance(review, dict) and _review_failed(review):
            return name, review
    return None, None


def _earlier_verifiers_passed(run_dir: Path, nodes: list[dict[str, Any]],
                              edges: list[dict[str, Any]], target: str) -> bool:
    """True when every verifier node earlier in topo order has a passing artefact."""
    order = _topo_order(nodes, edges)
    name_to_node = {str(n.get("name")): n for n in nodes if n.get("name")}
    for name in order:
        if name == target:
            return True
        wf_node = name_to_node.get(name, {})
        if not (wf_node.get("verifier_ref") or wf_node.get("type") == "verifier"):
            continue
        arts = _node_artifacts(run_dir, name, wf_node)
        verifier = arts.get("verifier") if isinstance(arts.get("verifier"), dict) else None
        if not (isinstance(verifier, dict) and _verifier_passed(verifier)):
            return False
    return True


def _any_other_verifier_hard_failed(run_dir: Path, nodes: list[dict[str, Any]],
                                    edges: list[dict[str, Any]],
                                    target: str) -> bool:
    """True when any verifier node other than ``target`` has a REFUTED/FAIL
    verdict. Case 2 only fires when the UNVERIFIED target is the *only* kind
    of verifier failure in the run — a parallel REFUTED means a code problem
    is what actually failed the run, not the environment.
    """
    return _find_other_verifier_hard_failed(run_dir, nodes, edges, target) is not None


def _find_other_verifier_hard_failed(run_dir: Path, nodes: list[dict[str, Any]],
                                     edges: list[dict[str, Any]],
                                     target: str) -> dict[str, Any] | None:
    """The first sibling verifier's payload when it has a REFUTED/FAIL verdict.

    Returns ``None`` when every other verifier either passed, is UNVERIFIED,
    or has no artefact. Used by :func:`_case_code` to surface the sibling's
    reason as the case-3 detail when the target is UNVERIFIED (case 2 filtered
    out) but a parallel REFUTED is the real reason the run failed.
    """
    order = _topo_order(nodes, edges)
    name_to_node = {str(n.get("name")): n for n in nodes if n.get("name")}
    for name in order:
        if name == target:
            continue
        wf_node = name_to_node.get(name, {})
        if not (wf_node.get("verifier_ref") or wf_node.get("type") == "verifier"):
            continue
        arts = _node_artifacts(run_dir, name, wf_node)
        verifier = arts.get("verifier") if isinstance(arts.get("verifier"), dict) else None
        if not isinstance(verifier, dict):
            continue
        status = str(verifier.get("status") or "").upper()
        if status in ("REFUTED", "FAIL") or verifier.get("pass") is False and status != "UNVERIFIED":
            return verifier
    return None


def _extract_implementer_notes(run_dir: Path) -> list[str]:
    """Up to 3 lines from ``impl-*.log`` that mention a relevant hint token."""
    notes: list[str] = []
    for path in sorted(run_dir.glob("impl-*.log")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            low = line.lower()
            if any(tok in low for tok in _NOTE_TOKENS):
                stripped = line.strip()[:280]
                if stripped:
                    notes.append(stripped)
                if len(notes) >= 3:
                    return notes
    return notes


def _strip_stream_json(text: str) -> str:
    """Drop stream-JSON lines from a detail before it is truncated or stored.

    A lane's raw thinking stream (``agent-*.live.jsonl``) is thousands of
    one-line JSON records; carrying them into a 2 KB operator-facing ``detail``
    buries the one line that says what failed. A *stream-JSON* line is a line
    that parses as a JSON object carrying a ``type`` key (the kickoff's
    definition). Plain lines and JSON records without ``type`` — structured
    errors such as ``{"error": "..."}`` — are evidence and are kept. A line
    that does not parse at all is kept too: it is text, not a stream record.
    """
    if not text:
        return text
    lines = text.splitlines()
    kept = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                value = json.loads(stripped)
            except (ValueError, TypeError):
                kept.append(line)
                continue
            if isinstance(value, dict) and "type" in value:
                continue
        kept.append(line)
    # Leave untouched input byte-identical (a trailing newline, say) so the
    # sanitiser is invisible to callers whose detail carries no stream records.
    return "\n".join(kept) if len(kept) != len(lines) else text


def _verifier_reason(payload: dict[str, Any]) -> str:
    """The verifier's reason field — first 800 chars across the candidate keys.

    ``missing`` and ``failures`` are read too: a *structured* verifier
    (``panel-completeness``) reports its failure as a list of absent keys rather
    than prose. Without them the run reached case 5 as "the cause was not
    classified" while the verifier's own artefact held the exact list — the
    most informative file in the run dir, unread.

    Stream-JSON lines are stripped *before* truncation: a raw thinking stream
    would otherwise fill the 800-char budget with records, pushing the actual
    failure out (RBF-25).
    """
    for key in ("reason", "error_summary", "reasons", "detail", "missing",
                "failures", "blocking"):
        v = payload.get(key)
        if v:
            text = "; ".join(str(x) for x in v) if isinstance(v, list) else str(v)
            return _strip_stream_json(text)[:800]
    return ""


def _extract_review_detail(text: str) -> str:
    """The first three reviewer reasons (or notes) as plain text, one per line.

    Returns ``""`` when the file is not JSON or carries no ``reasons``/``notes``
    block. The kickoff mandates plain text (not raw JSON) so the operator sees
    the reviewer's exact language instead of a comma-and-quote array dump.
    """
    if not text:
        return ""
    data: Any = None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        # A banner line or trailing log around the object: decode the first
        # JSON object that parses.
        decoder = json.JSONDecoder()
        for start in (i for i, ch in enumerate(text) if ch == "{"):
            try:
                data, _end = decoder.raw_decode(text, start)
                break
            except ValueError:
                continue
    if not isinstance(data, dict):
        return ""
    for key in ("reasons", "notes"):
        items = data.get(key)
        if isinstance(items, list) and items:
            lines = [str(x) for x in items[:3] if x]
            joined = "\n".join(lines)
            return _strip_stream_json(joined)[:800]
    return ""


def _decode_review_payload(text: str) -> dict[str, Any] | None:
    """The first JSON object in ``text`` (banner/log tolerant), or ``None``."""
    if not text:
        return None
    try:
        data: Any = json.loads(text)
    except (ValueError, TypeError):
        decoder = json.JSONDecoder()
        data = None
        for start in (i for i, ch in enumerate(text) if ch == "{"):
            try:
                data, _end = decoder.raw_decode(text, start)
                break
            except ValueError:
                continue
    return data if isinstance(data, dict) else None


# Where a reviewer records the person-action it wants taken. The framework-edit
# prompt uses ``reasons``; the generic inline reviewer contract uses ``notes``;
# ``next_action_recommended`` is what ``auto_repair._escalation`` reads first.
_ESCALATION_TEXT_KEYS = (
    "next_action_recommended", "person_action", "reasons", "notes",
)


def _first_review_text(payload: dict[str, Any]) -> str:
    """The reviewer's first actionable sentence, from the escalation fields."""
    for key in _ESCALATION_TEXT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            for item in value:
                text = str(item).strip() if item else ""
                if text:
                    return text
    return ""


def _escalate_verdict(payload: dict[str, Any]) -> bool:
    """True when a reviewer/eval artefact's verdict is ``escalate``."""
    return str(payload.get("verdict") or "").strip().lower() == "escalate"


def _reviewer_evidence(run_dir: Path,
                       review: dict[str, Any] | None) -> list[tuple[str, dict[str, Any], str]]:
    """Reviewer artefacts as ``(node_name, payload, evidence_path)``.

    A caller-supplied ``review`` (the ``_node_artifacts`` shape carries the
    parsed verdict plus the raw ``text``) wins. Otherwise prefer the
    engine-written ``review-verdict.json`` — it is rewritten every round — and
    fall back to the reviewer nodes' own ``review-<node>.json`` artefacts.
    """
    if isinstance(review, dict):
        payload = review
        if not any(key in payload for key in _ESCALATION_TEXT_KEYS):
            decoded = _decode_review_payload(str(payload.get("text") or ""))
            if decoded is not None:
                payload = {**decoded,
                           "verdict": payload.get("verdict") or decoded.get("verdict")}
        return [("reviewer", payload, "")]
    if not run_dir.is_dir():
        return []
    verdict_path = run_dir / "review-verdict.json"
    if verdict_path.is_file():
        paths = [verdict_path]
    else:
        paths = sorted(run_dir.glob("review-*.json"))
    out: list[tuple[str, dict[str, Any], str]] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        payload = _decode_review_payload(text)
        if payload is None:
            m = _VERDICT_RE.search(text)
            if not m:
                continue
            payload = {"verdict": m.group(1)}
        name = ("reviewer" if path.name == "review-verdict.json"
                else path.stem[len("review-"):])
        out.append((name, payload, str(path)))
    return out


def _case_escalated(run_dir: Path,
                    failed_name: str | None = None,
                    review: dict[str, Any] | None = None,
                    verifier: dict[str, Any] | None = None,
                    run_id: str | None = None,
                    home: Path | None = None) -> dict[str, Any] | None:
    """Case 1.8: the reviewer escalated to a person — never a code change.

    A reviewer ``escalate`` says the blocker is environmental or a harness bug,
    so re-running the verifier or revising the code cannot help. Evaluated
    BEFORE ``_failed_review``/``_case_code``: without this branch the verdict is
    absent from ``_RETRY_VERDICTS``, the failing verifier is named as
    ``failed_name``, and the hint blames the code with the verifier's reason
    (RBF-11 case a).

    The failing verifier (``failed_name``/``verifier``) is named only as
    context — its result is a symptom, not the cause.
    """
    for node_name, payload, evidence in _reviewer_evidence(run_dir, review):
        if not _escalate_verdict(payload):
            continue
        summary = _first_review_text(payload)[:300] or "the reviewer asked for a person"
        detail = ""
        if failed_name:
            detail = (
                f"Context only: {failed_name} reported a failure, but the "
                "reviewer escalated to a person — the failing check is not the cause"
            )
        if isinstance(verifier, dict):
            reason = _verifier_reason(verifier)
            if reason:
                detail = (detail + " " + reason).strip()
        return {
            "version": HINT_VERSION,
            "run_id": run_id or "",
            "failed_node": node_name or failed_name,
            "retryable": False,
            "strategy": "none",
            "from_node": node_name or failed_name,
            "needs_change": {
                "kind": "person",
                "summary": summary,
                "detail": detail[:800],
                "evidence": evidence,
            },
            "notes": [],
            "command": "",
            "computed_at": _now_iso(),
        }
    return None


def _tail_log(run_dir: Path, node_name: str, *, n: int = 20) -> str:
    """Last ``n`` lines of the most informative log for ``node_name``."""
    candidates = [run_dir / f"impl-{name}.log" for name in (node_name,)]
    candidates += [run_dir / f"agent-{node_name}.live.jsonl",
                   run_dir / "execute.log"]
    for path in candidates:
        if not path.is_file() or not path.name:
            continue
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16_384))
                data = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = data.splitlines()[-n:]
        if lines:
            # Strip BEFORE truncating: 20 stream-JSON records are far longer
            # than the 2000-char cap, so truncating first would spend the whole
            # detail on thinking tokens and drop the plain failure lines below
            # them (RBF-25: a run's retry hint carried 2 KB of stream JSON).
            return _strip_stream_json("\n".join(lines))[:2000]
    return ""


def _failure_class_for_node(home: Path, run_id: str,
                            node_name: str) -> tuple[str | None, str]:
    """``(failure_class, log_tail)`` for the latest ``node_attempts`` row.

    The ``log_tail`` carries the original error text so :func:`_is_auth` can
    spot ``401`` / ``credential`` tokens without an extra DB hit. Returns
    ``(None, "")`` when the table is missing or no row matches — case 4 then
    falls through to case 5.
    """
    if not node_name:
        return None, ""
    try:
        # Callers pass either a Path or a plain home string; db_for joins with
        # ``/`` and only accepts Path. Coercing here keeps a str home from
        # silently degrading the lookup to "no row" (the TypeError was swallowed
        # by the except below, so RB-33's reader stayed a dead end for str
        # callers even after the writer became honest).
        db = db_for(Path(home))
    except Exception:  # noqa: BLE001 — missing state.db: never raise
        return None, ""
    if not db.has_table("node_attempts"):
        return None, ""
    try:
        rows = db.rows(
            "SELECT failure_class FROM node_attempts "
            "WHERE run_id = ? AND node_id = ? ORDER BY attempt_no DESC LIMIT 1",
            (run_id, node_name),
        )
    except Exception:  # noqa: BLE001 — schema drift: never raise
        return None, ""
    if not rows:
        return None, ""
    return (str(rows[0].get("failure_class") or "") or None), ""


def _failure_class_for_any(home: Path, run_id: str
                           ) -> tuple[str | None, str | None]:
    """``(failure_class, node_id)`` for the most recent failed attempt in the run.

    Used when no verifier/reviewer artefact picked a failed node — we still
    need to surface the LLM-node that crashed with a provider-trouble class
    so case 4 / case 5 name the right node. Returns ``(None, None)`` when
    the table is missing or no failed row exists.
    """
    try:
        db = db_for(Path(home))  # str or Path callers (see _failure_class_for_node)
    except Exception:  # noqa: BLE001 — missing state.db: never raise
        return None, None
    if not db.has_table("node_attempts"):
        return None, None
    try:
        rows = db.rows(
            "SELECT node_id, failure_class FROM node_attempts "
            "WHERE run_id = ? AND result = 'failure' "
            "ORDER BY attempt_no DESC LIMIT 1",
            (run_id,),
        )
    except Exception:  # noqa: BLE001 — schema drift: never raise
        return None, None
    if not rows:
        return None, None
    row = rows[0]
    fc = str(row.get("failure_class") or "") or None
    node = str(row.get("node_id") or "") or None
    return fc, node


def _looks_like_http_auth(blob: str) -> bool:
    """True when ``blob`` contains a bare 401/403 within 30 chars of an HTTP
    context word. Substring ``in`` matching on digits is unreliable — it
    matches ``tokens_in=14012`` or ``cost=$0.21``. The proximity check is the
    smallest rule that keeps both negatives.
    """
    lower = blob.lower()
    if not any(tok in lower for tok in _AUTH_TOKENS):
        # No word-token auth hit — only count digit matches near an HTTP word.
        for m in _HTTP_AUTH_DIGITS.finditer(blob):
            start = max(0, m.start() - _HTTP_AUTH_PROXIMITY)
            end = min(len(blob), m.end() + _HTTP_AUTH_PROXIMITY)
            if _HTTP_AUTH_CONTEXT.search(blob[start:end]):
                return True
        return False
    return True


def _is_auth(run_dir: Path, node_name: str,
             verifier: dict[str, Any] | None) -> bool:
    """True when the verifier reason OR the node's log mentions an auth token.

    When ``node_name`` is empty the walk glob over ``impl-*.log`` happens
    anyway — case 4 needs the broadest possible auth-tokens sweep when no
    ``failed_name`` and no failed ``node_attempts`` row are available.
    """
    log_tail = ""
    if run_dir.is_dir():
        if node_name:
            log_tail = _tail_log(run_dir, node_name, n=40)
        else:
            blobs = []
            for path in sorted(run_dir.glob("impl-*.log")):
                try:
                    blobs.append(path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
            log_tail = "\n".join(blobs)[:8192]
    blob = " ".join([
        (verifier or {}).get("reason") or "",
        (verifier or {}).get("error_summary") or "",
        log_tail,
    ])
    return _looks_like_http_auth(blob)


def _build_command(strategy: str, run_id: str) -> str:
    """The hint's command string — never embeds ``--ack-change`` or ``--force``.

    The board verb appends those flags on its own when the operator typed them.
    Baking them into the hint would couple the hint to a particular operator
    action and make the hint's `command` field unreliable for read-only
    consumers (the run page, the IDE shell, ``mini-ork recover --strategy
    verify``).
    """
    if strategy == "resume-cost":
        return f"mini-ork resume {run_id}"
    if strategy == "none":
        return ""
    return " ".join(["mini-ork recover", run_id, "--strategy", strategy])


def _case_environment(run_dir: Path, recipe: str, home: Path,
                      run_id: str, failed_name: str,
                      verifier: dict[str, Any]) -> dict[str, Any] | None:
    """Case 2: verifier UNVERIFIED / unreachable-precondition while earlier verifiers passed.

    A verifier that *passed* (``pass: true``) or did not gate the run
    (``gating: false``) cannot be an environment fault, even when its status
    is ``UNVERIFIED``: a skipped, non-gating typecheck is a pass, not a
    blocked precondition (RBF-11 case c).
    """
    if verifier.get("pass") is True or verifier.get("gating") is False:
        return None
    status = str(verifier.get("status") or "").upper()
    reason_text = str(
        verifier.get("reason") or verifier.get("error_summary") or ""
    ).lower()
    reach = status == "UNVERIFIED" or (
        verifier.get("pass") is False
        and any(tok in reason_text for tok in _UNREACH_TOKENS)
    )
    if not reach:
        return None
    nodes, edges = _recipe_workflow(home, recipe)
    if not _earlier_verifiers_passed(run_dir, nodes, edges, failed_name):
        return None
    if _any_other_verifier_hard_failed(run_dir, nodes, edges, failed_name):
        return None
    notes = _extract_implementer_notes(run_dir)
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": failed_name,
        "retryable": True,
        "strategy": "verify",
        "from_node": failed_name,
        "needs_change": {
            "kind": "environment",
            "summary": f"The {failed_name} check could not reach something it needs",
            "detail": _verifier_reason(verifier),
            "evidence": str(verifier.get("evidence_path") or ""),
        },
        "notes": notes,
        "command": _build_command("verify", run_id),
        "computed_at": _now_iso(),
    }


def _case_code(failed_name: str | None,
               verifier: dict[str, Any] | None,
               review: dict[str, Any] | None,
               run_id: str,
               sibling_hard_fail: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Case 3: verifier REFUTED/FAIL (not case 2) or reviewer reject/fail/needs_revision.

    ``UNVERIFIED`` is case 2's signature — when case 2 did not match (because
    earlier verifiers failed), the failure is treated as code, not environment.
    The command is the bare ``mini-ork recover <run>`` so an operator with
    ``--force`` can still kick the recovery (which is what the board verb does).

    Order of preference for the detail (the operator-facing string):

      1. Reviewer reasons (when ``review`` is needs_revision/reject/fail).
         The reviewer is authoritative on rework — its language wins.
      2. The target verifier's own reason, when it is REFUTED/FAIL.
      3. A REFUTED/FAIL sibling's reason: the target may be UNVERIFIED (case 2
         filtered out), but a REFUTED sibling means the code itself is wrong,
         so the operator sees THAT verifier's reason, not an empty string.
    """
    summary = "The change was judged wrong — it needs a revision"
    detail = ""
    if isinstance(review, dict) and _review_failed(review):
        detail = _extract_review_detail(str(review.get("text") or ""))
    if not detail and isinstance(verifier, dict):
        status = str(verifier.get("status") or "").upper()
        if status != "UNVERIFIED":
            detail = _verifier_reason(verifier)
    if not detail and isinstance(sibling_hard_fail, dict):
        detail = _verifier_reason(sibling_hard_fail)
    if not detail:
        return None  # case 2 already filtered; nothing left to report
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": failed_name,
        "retryable": False,
        "strategy": "none",
        "from_node": failed_name,
        "needs_change": {
            "kind": "code",
            "summary": summary,
            "detail": detail[:800],
            "evidence": "",
        },
        "notes": [],
        "command": "",
        "computed_at": _now_iso(),
    }


def _case_provider_trouble(home: Path, run_id: str, run_dir: Path,
                           failed_name: str | None,
                           verifier: dict[str, Any] | None) -> dict[str, Any] | None:
    """Case 4: LLM node with provider-trouble failure_class, retryable.

    Looks up the failure class from ``node_attempts``. When ``failed_name``
    is None (no verifier/reviewer fired) we still probe the latest failed
    attempt across the whole run so an infra_interrupt on the implementer
    surfaces as the right hint instead of falling through to case 5.

    Auth tokens in any impl log also qualify — a missing failure_class row
    (older runs, schema drift) must not hide a 401.
    """
    fc = None
    any_node_name: str | None = None
    node_for_log = failed_name or ""
    if failed_name:
        fc, _ = _failure_class_for_node(home, run_id, failed_name)
    if not fc:
        fc, any_node_name = _failure_class_for_any(home, run_id)
        if fc and any_node_name:
            node_for_log = any_node_name

    # Auth check uses the most recent failed LLM node's tail — or any impl
    # log when no failed row is recorded. The walk-glob inside ``_is_auth``
    # already handles an empty node name (it scans all impl-*.log tails
    # when ``node_name`` is empty), so a bare credential hit is enough.
    auth_node = node_for_log
    if not auth_node:
        auth_node = _latest_impl_log_node(run_dir)
    auth = _is_auth(run_dir, auth_node, verifier) if auth_node else False
    if auth:
        label = failed_name or any_node_name or auth_node or "implementer"
        return {
            "version": HINT_VERSION,
            "run_id": run_id,
            "failed_node": label,
            "retryable": True,
            "strategy": "resume",
            "from_node": label,
            "needs_change": {
                "kind": "credentials",
                "summary": "The provider rejected the call (auth/credential)",
                "detail": _verifier_reason(verifier or {}),
                "evidence": "",
            },
            "notes": [],
            "command": _build_command("resume", run_id),
            "computed_at": _now_iso(),
        }

    if not fc:
        return None
    policy = recovery_policy(fc)
    if policy.get("marks_run_failed"):
        return None
    is_trouble = auto_recoverable(fc) or fc == PROVIDER_LIMIT
    if not is_trouble:
        return None
    label = failed_name or any_node_name or node_for_log
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": label,
        "retryable": True,
        "strategy": "resume",
        "from_node": label,
        "needs_change": None,
        "notes": [],
        "command": _build_command("resume", run_id),
        "computed_at": _now_iso(),
    }


def _latest_impl_log_node(run_dir: Path) -> str | None:
    """The node name of the lexicographically-last ``impl-*.log`` in the run
    dir. Used by case 4 when no ``failed_name`` and no failed ``node_attempts``
    row exist but the run dir still carries impl output to walk for auth hits.
    """
    paths = sorted(run_dir.glob("impl-*.log")) if run_dir.is_dir() else []
    if not paths:
        return None
    last = paths[-1]
    name = last.name[len("impl-"):-len(".log")]
    return name or None


def _end_finish_reasons(home: Path, run_id: str) -> dict[str, str] | None:
    """``node_id -> finish_reason`` from each node's LATEST ``node_end``.

    Rows arrive in insertion order, so a later write wins: a node that failed
    and was then re-run to ``done`` reads as ``done``. ``None`` when the
    lifecycle is unreadable — the caller must then not claim a node is finished
    rather than guess.
    """
    events = _run_node_events(home, run_id)
    if events is None:
        return None
    out: dict[str, str] = {}
    for ev in events:
        if ev.get("event_type") != "node_end":
            continue
        try:
            payload = json.loads(ev.get("payload_json") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        node_id = str(payload.get("node_id") or ev.get("node_id") or "")
        if node_id:
            out[node_id] = str(payload.get("finish_reason") or "")
    return out


def _publisher_node(ends: dict[str, str]) -> str:
    """The latest node id whose name looks like a publisher (``""`` on miss)."""
    found = ""
    for node_id in ends:
        if "publisher" in node_id.lower():
            found = node_id
    return found


def _last_unfinished_node(home: Path, run_id: str, run_dir: Path,
                          fallback: str | None) -> str | None:
    """``fallback``, unless a node that has NOT finished ``done`` can be named.

    The done-node invariant for case 5: a node that finished ``done`` is not
    where the run stopped, so it must not be the *preferred* label — naming it
    sends the operator hunting a fix in a step that succeeded. When the
    fallback finished ``done`` (or is absent), the publisher is named instead
    *if it abstained*: the withheld publish is then the run's real last word.

    When neither is available the fallback is kept as the best-effort label
    (the summary already says the cause was not classified) rather than
    regressing to a bare "?": this hint is advisory, and an unnameable node is
    worse than an imprecise one. The lifecycle being unreadable (``None``)
    likewise keeps the fallback — absence of evidence is not evidence that the
    node finished.
    """
    ends = _end_finish_reasons(home, run_id)
    if ends is None:
        return fallback
    if fallback and str(ends.get(fallback) or "").lower() != "done":
        return fallback
    publisher = _publisher_node(ends)
    if publisher and str(ends.get(publisher) or "").lower() in _ABSTAIN_FINISH:
        return publisher
    return fallback


def _case_unknown(run_dir: Path, failed_name: str | None, run_id: str,
                  fallback_name: str | None = None) -> dict[str, Any]:
    """Case 5: not classified — surface the last log lines so the operator can decide.

    ``fallback_name`` is the most recent failed LLM-node (when no
    verifier/reviewer fired) so the summary names something concrete. It is
    computed by :func:`_last_unfinished_node`, so it never names a node whose
    latest ``node_end`` finished ``done`` — and names the publisher when the
    publish was withheld.
    """
    label = failed_name or fallback_name
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": label,
        "retryable": False,
        "strategy": "none",
        "from_node": label,
        "needs_change": {
            "kind": "unknown",
            # Never "Failed at ?": a question mark in a sentence the operator
            # reads as fact reads as a bug in the page, not as a missing name.
            # When every lookup came back empty, say that instead.
            "summary": (f"Failed at {label}; the cause was not classified" if label
                        else "The run failed; the cause was not classified"),
            "detail": _tail_log(run_dir, label or ""),
            "evidence": "",
        },
        "notes": [],
        "command": "",
        "computed_at": _now_iso(),
    }


def _nodes_from_events(home: Path, run_id: str) -> list[dict[str, Any]]:
    """Node names recovered from ``run_events``, in first-start order.

    The fallback for :func:`_recipe_workflow` when the recipe cannot be
    resolved: a run whose workflow was synthesised per-run (``orch-smoke``) or
    whose engine root has since been deleted leaves ``find_recipe`` empty, and
    every artefact lookup keyed on node names then comes back blind — the run
    classifies as "Failed at ?" although its node events name every node that
    ran. Ordering is by first ``node_start`` so it stands in for topo order.
    """
    events = _run_node_events(home, run_id)
    if not events:
        return []
    names: list[str] = []
    for ev in events:
        if ev.get("event_type") != "node_start":
            continue
        try:
            payload = json.loads(ev.get("payload_json") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        nid = str(payload.get("node_id") or "")
        if nid and nid not in names:
            names.append(nid)
    return [{"name": nid} for nid in names]


def _case_stopped(notes: str, run_id: str) -> dict[str, Any] | None:
    """Case 1.7 — a run the operator killed is not a failure to diagnose.

    ``board kill`` and the CLI append ``killed-by-user`` to ``task_runs.notes``
    (``'; '``-separated, append-only). ``auto_repair`` already refuses to touch
    such a run — but only once the hint says so. Without this case a killed run
    that never started a node falls through to case 5, and the board shows an
    unexplained red row for work the operator deliberately stopped.

    Evaluated AFTER case 1.6: a run killed *mid-node* has a dangling
    ``node_start`` and is still an ``interrupted`` run (whose own consumer
    carries the ``killed-by-user`` veto). This case only claims the runs that
    died before any node began.
    """
    if not any(seg.strip().startswith("killed-by-user") for seg in notes.split(";")):
        return None
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": None,
        "retryable": False,
        "strategy": "none",
        "from_node": None,
        "needs_change": {
            "kind": "stopped",
            "summary": "Stopped by the operator — not a failure to repair",
            "detail": _strip_stream_json(notes)[:800],
            "evidence": "task_runs.notes: killed-by-user",
        },
        "notes": [],
        "command": "",
        "computed_at": _now_iso(),
    }


def _case_blocked(home: Path, run_dir: Path, run_id: str) -> dict[str, Any] | None:
    """Case 1.75 — the implementer stopped at a wall and wrote down why.

    Sending it back meets the same wall, so this is a person's action. Evaluated
    BEFORE the reviewer cases: in a revise round the earlier ``needs_revision``
    artefact is still in the run dir and would call the wall a code problem.
    """
    events = _run_node_events(home, run_id)
    if not events:
        return None
    from mini_ork.acp.task_state import _failing_node
    failing = _failing_node(events)
    if failing is None or failing[1] != "impl_blocked":
        return None
    node = failing[0]
    from mini_ork.cli.execute_handlers import blocked_report_path
    report = blocked_report_path(str(run_dir), node)
    try:
        text = Path(report).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    reason, _, detail = text.partition("\n")
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": node,
        "retryable": False,
        "strategy": "none",
        "from_node": node,
        "needs_change": {
            "kind": "person",
            "summary": reason.strip().lstrip("# ")[:300] or f"{node} stopped at a wall",
            "detail": detail.strip()[:800],
            "evidence": report if text else "",
        },
        "notes": [],
        "command": "",
        "computed_at": _now_iso(),
    }


def _case_not_started(home: Path, run_dir: Path, run_id: str, notes: str,
                      nodes: list[dict[str, Any]],
                      edges: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Case 3.6 — the run never entered a node, so nothing has to be redone.

    Two shapes reach here, both with zero ``node_start`` events:

      * a ``plan.json`` and no execution — the run died in the hand-off from
        planning to execution (the dispatcher was reaped, or the first node's
        spawn failed). The plan is already paid for, so the cheap fix is to
        resume at the top of the workflow rather than re-plan: the hint points
        ``--from-node`` at the first node.
      * no ``plan.json`` either — the dispatcher died during planning and left
        nothing but the reaper's ``notes`` (``reaped: dispatcher pid N gone``).
        There is nothing to reuse, but that note *is* the whole story, so it is
        surfaced instead of a bare "?".

    Evaluated LAST, just before case 5: it asserts an absence, so every case
    with something positive to report (a dead lane, an infra attempt) must win
    first. A plan-stage quota death also has zero ``node_start`` events, and its
    cause — not its emptiness — is what the operator needs
    (``_case_planner_lane`` owns it).
    """
    events = _run_node_events(home, run_id)
    if events is None:
        return None
    if any(ev.get("event_type") == "node_start" for ev in events):
        return None
    has_plan = (run_dir / "plan.json").is_file()
    order = _topo_order(nodes, edges)
    first_node = order[0] if order else None

    if has_plan:
        summary = ("The plan was built but no node ever ran — resume from the "
                   "first node instead of re-planning")
        evidence = "plan.json present; 0 node_start events"
    else:
        summary = "The run stopped before executing: no node ever started"
        evidence = "0 node_start events"
    from_node = first_node if has_plan else None
    command = " ".join(
        ["mini-ork recover", run_id, "--strategy", "resume"]
        + (["--from-node", from_node] if from_node else [])
    )
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": from_node,
        "retryable": True,
        "strategy": "resume",
        "from_node": from_node,
        "needs_change": {
            "kind": "not-started",
            "summary": summary,
            "detail": _strip_stream_json(notes)[:800] or _tail_log(run_dir, ""),
            "evidence": evidence,
        },
        "notes": [],
        "command": command,
        "computed_at": _now_iso(),
    }


def _case_cost_pause(run_id: str) -> dict[str, Any]:
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": None,
        "retryable": True,
        "strategy": "resume-cost",
        "from_node": None,
        "needs_change": {
            "kind": "budget",
            "summary": "Paused at the cost cap",
            "detail": "",
            "evidence": "",
        },
        "notes": [],
        "command": _build_command("resume-cost", run_id),
        "computed_at": _now_iso(),
    }


# ── lane-unavailable case ──────────────────────────────────────────────────

def _failed_lane_rows(home: Path, run_id: str) -> list[dict[str, Any]]:
    """Failed ``llm_calls`` rows for ``run_id``, latest first."""
    try:
        db = db_for(home)
    except Exception:  # noqa: BLE001 — missing state.db: never raise
        return []
    if not db.has_table("llm_calls"):
        return []
    try:
        return db.rows(
            "SELECT model_id, provider, feature_name, actor, error_category, "
            "error_message, ts FROM llm_calls WHERE run_id = ? AND status = 'failed' "
            "ORDER BY id DESC",
            (run_id,),
        )
    except Exception:  # noqa: BLE001 — schema drift: never raise
        return []


def _row_alias(row: dict[str, Any]) -> str:
    """The lane alias a failed ``llm_calls`` row was dispatched under.

    ``actor`` is the alias when the executor recorded one; otherwise the
    ``feature_name`` after ``mini-ork:`` (``mini-ork:codex_lens`` →
    ``codex_lens``). A reflect-time call carries its own feature name
    (``gradient-extract``) — the caller filters those out by requiring the
    alias to be one this run actually dispatched.
    """
    actor = str(row.get("actor") or "").strip()
    if actor:
        return actor
    feat = str(row.get("feature_name") or "")
    if ":" in feat:
        return feat.split(":", 1)[1].strip()
    return feat.strip()


def _record_mark_and_result(data: Any) -> tuple[bool, str]:
    """``(carries_429_mark, result_text)`` from one decoded stream record.

    A record is either an ``agent-*.live.jsonl`` wrapper ``{"seq", "stream",
    "t", "line"}`` whose ``line`` string holds the provider's raw JSON, or a
    bare provider record. The dead-lane mark is read off the *provider* record:
    the quota/auth wording in ``result`` is required, and ``is_error`` /
    ``api_error_status == 429`` / a ``(429)`` in that wording is only an extra
    gate — never a mark alone, or a transient 529/connection error would read as
    a dead lane. It is never read off the surrounding raw stream text — a healthy
    node's transcript can quote a different node's 429 inside a ``tool_result``
    (which carries no top-level ``result`` and is therefore never a match).
    ``(False, "")`` when ``data`` is not a record or carries a mark-less/absent
    ``result``.
    """
    if not isinstance(data, dict):
        return False, ""
    record: Any = data
    line = data.get("line")
    if isinstance(line, str) and line:
        try:
            decoded = json.loads(line)
        except (ValueError, TypeError):
            decoded = None
        if isinstance(decoded, dict):
            record = decoded
    if not isinstance(record, dict):
        return False, ""
    raw = record.get("result")
    res = raw if isinstance(raw, str) else ""
    # The dead-lane wording (quota/auth) is REQUIRED. A bare ``is_error`` record
    # is a transient provider failure — a 529 "Overloaded. Please retry.", a
    # connection error — not a wall the operator must switch lanes for, and
    # ``api_error_status == 429`` alone is likewise a rate limit, not a quota.
    # The 429 signals survive only as an extra gate on top of the wording; they
    # never mark on their own, or a retryable overload would read as a dead lane.
    wording = bool(res and _LEGACY_QUOTA_RE.search(res))
    gate = bool(
        record.get("is_error")
        or record.get("api_error_status") == 429
        or (res and _LEGACY_429_RE.search(res))
    )
    if wording and gate:
        return True, res
    # Codex app-server terminal events carry the provider's words in ``message``
    # (``type:"error"``) or ``error.message`` (``type:"turn.failed"``) — never
    # in a ``result`` field, and often without any 429 (the account-plan limit
    # prints "You've hit your usage limit … try again at <date>"). Those types
    # are provider failure events already, so the wording alone marks; the
    # is_error/429 gate above applies only to ``result`` records, where a
    # transient overload must not read as a dead lane.
    err_msg = ""
    rtype = record.get("type")
    if rtype == "error":
        m = record.get("message")
        err_msg = m if isinstance(m, str) else ""
    elif rtype == "turn.failed":
        err = record.get("error")
        if isinstance(err, dict):
            m = err.get("message")
            err_msg = m if isinstance(m, str) else ""
    if err_msg and _LEGACY_QUOTA_RE.search(err_msg):
        return True, err_msg
    return False, ""


def _stream_lane_mark(text: str, *, record_only: bool,
                      limit: int = 400) -> tuple[bool, str]:
    """``(carries_429_mark, detail)`` for one legacy lane stream.

    ``record_only`` streams (``agent-*.live.jsonl``) are scanned for decodable
    JSON records; the detail is the ``result`` text of the first whose provider
    record carries the 429/quota mark. Plain-text streams (``impl-*.log``) are
    scanned for the first line carrying the wording. ``detail`` (≤ ``limit``
    chars) is only ever returned alongside a mark; ``(False, "")`` when the
    stream carries none.
    """
    if record_only:
        decoder = json.JSONDecoder()
        idx = 0
        while True:
            start = text.find("{", idx)
            if start < 0:
                break
            try:
                data, end = decoder.raw_decode(text, start)
            except ValueError:
                idx = start + 1
                continue
            idx = end
            marked, res = _record_mark_and_result(data)
            if marked:
                return True, res[:limit]
        return False, ""
    for line in text.splitlines():
        # Both patterns are required (as in r1): a lone ``(429)`` is a rate
        # limit and a lone ``billing``/``credits`` mention is chatter — only a
        # line that carries the 429 *and* the quota/auth wording is a dead lane.
        if _LEGACY_429_RE.search(line) and _LEGACY_QUOTA_RE.search(line):
            stripped = line.strip()
            if stripped:
                return True, stripped[:limit]
    return False, ""


def _legacy_lane_failures(run_dir: Path) -> list[tuple[str, str]]:
    """Every ``(node_id, detail)`` legacy lane failure in ``run_dir``, in
    sorted-file order.

    A pre-0021 (or pre-fix) run wrote NULL ``error_category``, so the 429 lives
    only in an ``agent-<node>.live.jsonl`` / ``impl-<node>.log``. The node id
    comes from the file name, the detail from the marker-carrying record's
    ``result`` text (≤ 400 chars). Returning *all* matches (not just the first)
    lets the caller drop healthy nodes: a node whose transcript merely quotes
    another node's 429 is not a failure, and only its own ``node_end`` can say
    whether it died. ``[]`` when no file carries the mark.
    """
    out: list[tuple[str, str]] = []
    if not run_dir.is_dir():
        return out
    for pattern, prefix, suffix, record_only in (
        ("agent-*.live.jsonl", "agent-", ".live.jsonl", True),
        ("impl-*.log", "impl-", ".log", False),
    ):
        for path in sorted(run_dir.glob(pattern)):
            name = path.name
            if not (name.startswith(prefix) and name.endswith(suffix)):
                continue
            node = name[len(prefix):-len(suffix)]
            if not node:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            marked, detail = _stream_lane_mark(text, record_only=record_only)
            if marked:
                out.append((node, detail))
    return out


def _node_start_lanes(home: Path, run_id: str
                      ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """``(starts, ends)`` from ``run_events`` — ``starts`` in created order,
    each ``{"node_id", "model_lane"}``; ``ends`` maps node_id → last
    finish_reason."""
    starts: list[dict[str, Any]] = []
    ends: dict[str, str] = {}
    try:
        db = db_for(home)
    except Exception:  # noqa: BLE001 — missing state.db: never raise
        return starts, ends
    if not db.has_table("run_events"):
        return starts, ends
    try:
        rows = db.rows(
            "SELECT event_type, payload_json FROM run_events WHERE run_id = ? "
            "ORDER BY created_at ASC, event_id ASC",
            (run_id,),
        )
    except Exception:  # noqa: BLE001 — schema drift: never raise
        return starts, ends
    for r in rows:
        try:
            payload = json.loads(r.get("payload_json") or "{}")
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            continue
        nid = str(payload.get("node_id") or "")
        et = r.get("event_type")
        if et == "node_start":
            starts.append({"node_id": nid,
                           "model_lane": str(payload.get("model_lane") or "")})
        elif et == "node_end" and nid:
            ends[nid] = str(payload.get("finish_reason") or "done")
    return starts, ends


def _failed_node_for_alias(starts: list[dict[str, Any]], ends: dict[str, str],
                           alias: str) -> str | None:
    """The first node (start order) whose ``node_start.model_lane`` == ``alias``
    and whose last ``node_end.finish_reason != "done"`` — a node with no
    ``node_end`` counts as failed (the run died mid-node), matching the legacy
    path. ``None`` when every such node finished: a node that ended ``done`` is
    never named as the failure (Opus r2 review)."""
    for s in starts:
        if s.get("model_lane") != alias:
            continue
        nid = str(s.get("node_id") or "")
        if nid and ends.get(nid) != "done":
            return nid
    return None


def _workflow_alias_map(starts: list[dict[str, Any]]
                        ) -> tuple[dict[str, list[str]], dict[str, str]]:
    """``(alias -> [node_id …], node_id -> alias)`` from this run's ``node_start``
    payloads, in start order.

    Only nodes that actually started contribute — a reflect-time call
    (``gradient-extract``, ``pattern-induct``, ``rubric``) has no ``node_start``,
    so its alias can never enter the map and be mistaken for the node that
    killed the run. Payloads without a ``model_lane`` contribute nothing.
    """
    by_alias: dict[str, list[str]] = {}
    node_alias: dict[str, str] = {}
    for s in starts:
        nid = str(s.get("node_id") or "")
        lane = str(s.get("model_lane") or "")
        if not nid or not lane:
            continue
        node_alias[nid] = lane
        by_alias.setdefault(lane, [])
        if nid not in by_alias[lane]:
            by_alias[lane].append(nid)
    return by_alias, node_alias


def _case_lane_unavailable(home: Path, run_id: str, run_dir: Path,
                           recipe: str) -> dict[str, Any] | None:
    """A dead lane (quota/auth) on one of the run's *own* workflow nodes →
    suggest a healthy lane and tell the operator to switch.

    Only aliases this run actually dispatched are eligible: the map is built
    from ``run_events`` ``node_start.model_lane`` payloads, so a reflect-time
    call (``gradient-extract``, ``pattern-induct``, ``rubric``) can never be
    mistaken for the node that killed the run — the r1 live bug, where the
    newest row was always a post-workflow call. When no workflow-alias failure
    exists the case declines (returns ``None``) and cases 4/5 decide.
    Evaluated BEFORE cases 4 and 5.

    A run that died in the *plan stage* — no ``node_start`` was ever written —
    has no alias map at all, so the node-scoped logic below cannot run. That
    case is delegated to ``_case_planner_lane``: the planner's own quota/auth
    failure is just as actionable, and it is the only explanation available.
    """
    rows = _failed_lane_rows(home, run_id)
    if not rows:
        return None
    starts, ends = _node_start_lanes(home, run_id)
    by_alias, node_alias = _workflow_alias_map(starts)
    if not starts:
        lane_hint = _case_planner_lane(home, run_id, rows)
        if lane_hint is not None:
            return lane_hint
        return _case_planner_shape(home, run_id, rows,
                                   _run_notes(home, run_id))
    if not by_alias:
        return None

    candidates = [r for r in rows if _row_alias(r) in by_alias]
    if not candidates:
        return None

    # A quota/auth row only names a dead lane if a node using that alias did
    # not finish: an alias whose every node ended ``done`` recovered (retry,
    # fallback lane) and must not become the hint's failed node.
    quota_rows = [r for r in candidates
                  if r.get("error_category") in ("quota", "auth")
                  and any(ends.get(nid) != "done"
                          for nid in by_alias.get(_row_alias(r), []))]
    # Legacy rows only: a row that already carries *any* ``error_category``
    # (``capacity``, ``network``, …) was classified by the executor and is not a
    # dead-lane row, so the stream-wording heuristic must not run over it.
    # ``unknown`` is the exception: it means the executor FAILED to classify
    # (e.g. a pre-fix run whose codex ``turn.failed`` usage-limit text carried
    # no 429 for ``classify_error`` to key on), so it is treated like NULL and
    # the heuristic still runs over the row.
    legacy_candidates = [r for r in candidates
                         if str(r.get("error_category") or "").strip() in ("", "unknown")]
    if quota_rows:
        row = quota_rows[0]
        alias = _row_alias(row)
        error_kind = str(row.get("error_category") or "quota")
        failed_node = _failed_node_for_alias(starts, ends, alias)
        detail = _strip_stream_json(str(row.get("error_message") or ""))[:400]
    else:
        # Legacy: NULL error_category. The 429 lives in the provider stream, not
        # the row. Each candidate must be a node this run actually dispatched
        # (``node_alias``) whose own ``node_end`` did not say ``done`` — a
        # missing end counts as failed (the run aborted mid-node) — and whose
        # alias has a *legacy* row (NULL category; a categorised row is never a
        # dead-lane row). That drops a healthy node whose transcript merely
        # *quotes* another node's 429, never borrows the lane from an unrelated
        # alias, and never resurrects a categorised transient failure. Prefer a
        # node whose end explicitly failed over one whose end is missing.
        matches: list[tuple[str, str, str]] = []
        for cand_node, cand_detail in _legacy_lane_failures(run_dir):
            cand_alias = node_alias.get(cand_node, "")
            if not cand_alias or ends.get(cand_node) == "done":
                continue
            if not any(_row_alias(r) == cand_alias for r in legacy_candidates):
                continue
            matches.append((cand_node, cand_alias, cand_detail))
        if not matches:
            return None
        node, alias, detail = next(
            (m for m in matches if ends.get(m[0]) not in (None, "done")),
            matches[0],
        )
        row = next(r for r in legacy_candidates if _row_alias(r) == alias)
        failed_node = node
        error_kind = "quota"

    lane = str(row.get("model_id") or "")
    provider = str(row.get("provider") or "")
    if not lane or not alias:
        return None
    if error_kind not in ("quota", "auth"):
        error_kind = "quota"

    nodes, _edges = _recipe_workflow(home, recipe)
    using = [n for n in nodes if str(n.get("model_lane") or "") == alias]
    # ``nodes`` = workflow declaration order first (the operator-facing order the
    # ``fix_steps`` test pins), then any node this run dispatched under the alias
    # that the recipe does not list.
    using_names: list[str] = []
    for name in ([str(n.get("name")) for n in using if n.get("name")]
                 + list(by_alias.get(alias, []))):
        if name and name not in using_names:
            using_names.append(name)
    node_types = [str(n.get("type") or "") for n in using if n.get("type")]

    suggestions: list[dict[str, str]] = []
    code = False
    try:
        from mini_ork.recovery import lane_suggest
        code = any(t in lane_suggest.CODE_ROLES for t in node_types)
        suggestions = lane_suggest.suggest(
            home, failed_lane=lane, alias=alias, node_types=node_types,
            db=db_for(home), limit=3,
        )
    except Exception:  # noqa: BLE001 — suggestions are advisory, never fatal
        suggestions = []

    command = ""
    if suggestions:
        command = f"mini-ork recover {run_id} --lane {alias}={suggestions[0]['lane']}"
    summary = (f"{lane} is out of quota" if error_kind == "quota"
               else f"{lane} rejected the credentials")
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": failed_node,
        "retryable": True,
        "strategy": "resume",
        "from_node": failed_node,
        "needs_change": {
            "kind": "lane",
            "summary": summary,
            "detail": detail,
            "lane": lane,
            "alias": alias,
            "provider": provider,
            "error_kind": error_kind,
            "nodes": using_names,
            "suggestions": suggestions,
            "code": code,
        },
        "notes": [],
        "command": command,
        "computed_at": _now_iso(),
    }


def _case_planner_lane(home: Path, run_id: str,
                       rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Plan-stage quota/auth failure → the same lane-switch hint, but no node.

    Only for a run that recorded *no* ``node_start`` at all: the planner LLM
    call is what failed, so there is no workflow node to name and the
    node-scoped logic in ``_case_lane_unavailable`` cannot run. The failed
    row's alias (``planner``) stands in for the node, and ``from_node`` stays
    empty so a repair re-plans from the top rather than resuming a node that
    never existed.

    Only a *categorised* row (``quota``/``auth``) qualifies, and it must be
    the *only* kind of failed plan-stage row: a single shape/unknown failure
    means the chain did not die of credentials, so blaming the one auth row
    would switch away from a lane that actually produced output (RBF-11 case
    b — ``--lane planner=glm`` was suggested although glm had failed shape 3×).
    Those mixed runs fall through to ``_case_planner_shape`` / case 5.
    """
    if not rows:
        return None
    if any(str(r.get("error_category") or "") not in ("quota", "auth")
           for r in rows):
        return None
    dead = list(rows)
    row = dead[0]
    alias = _row_alias(row)
    lane = str(row.get("model_id") or "")
    provider = str(row.get("provider") or "")
    if not alias or not lane:
        return None
    error_kind = str(row.get("error_category") or "quota")
    detail = _strip_stream_json(str(row.get("error_message") or ""))[:400]

    suggestions: list[dict[str, str]] = []
    try:
        from mini_ork.recovery import lane_suggest
        suggestions = lane_suggest.suggest(
            home, failed_lane=lane, alias=alias, node_types=["planner"],
            db=db_for(home), limit=3,
        )
    except Exception:  # noqa: BLE001 — suggestions are advisory, never fatal
        suggestions = []

    command = ""
    if suggestions:
        command = f"mini-ork recover {run_id} --lane {alias}={suggestions[0]['lane']}"
    summary = (f"{lane} is out of quota before planning"
               if error_kind == "quota"
               else f"{lane} rejected the credentials before planning")
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": alias,
        "retryable": True,
        "strategy": "resume",
        "from_node": None,
        "needs_change": {
            "kind": "lane",
            "summary": summary,
            "detail": detail,
            "lane": lane,
            "alias": alias,
            "provider": provider,
            "error_kind": error_kind,
            "nodes": [alias],
            "suggestions": suggestions,
            "code": False,
        },
        "notes": [],
        "command": command,
        "computed_at": _now_iso(),
    }


def _is_shape_row(row: dict[str, Any]) -> bool:
    """True when a failed plan-stage row is a shape rejection.

    ``classify_error`` has no ``shape`` category — a rejected planner payload
    lands as ``unknown``/NULL with the dispatch error text
    ``"dispatch result failed shape check (...)"``. Match the text, not the
    category (RBF-11 case b).
    """
    if str(row.get("error_category") or "").strip().lower() == "shape":
        return True
    message = str(row.get("error_message") or "").lower()
    return "failed shape check" in message or "shape check" in message


def _case_planner_shape(home: Path, run_id: str,
                        rows: list[dict[str, Any]],
                        notes: str = "") -> dict[str, Any] | None:
    """Plan-stage shape rejection → retry the plan; do not switch lanes.

    Every lane in the chain rejected the planner's output shape, so the
    failure is the planner's output, not a dead credential (RBF-11 case b).
    The hint stays ``kind: "lane"`` (the existing vocabulary) but carries an
    EMPTY ``suggestions`` list: ``auto_repair.decide`` switches lane whenever
    a suggestion exists, which is exactly the wrong fix — the named lanes all
    failed shape.

    Fires on: a failed row whose text is a shape check, or the run note
    ``planner_dispatch_rc_65`` (``plan.py`` records the dispatcher's rc).
    """
    shape_rows = [r for r in rows if _is_shape_row(r)]
    rc65 = "planner_dispatch_rc_65" in str(notes or "")
    if not shape_rows and not rc65:
        return None
    # ``rows`` is latest-first; reverse for dispatch order and de-dupe.
    lanes: list[str] = []
    for row in reversed(shape_rows):
        lane = str(row.get("model_id") or "")
        if lane and lane not in lanes:
            lanes.append(lane)
    alias = _row_alias(shape_rows[0]) if shape_rows else "planner"
    provider = str(shape_rows[0].get("provider") or "") if shape_rows else ""
    detail = "; ".join(
        _strip_stream_json(str(r.get("error_message") or ""))[:200]
        for r in shape_rows[:3]
    )
    if not detail:
        detail = "the planner dispatcher returned rc 65 (shape rejection)"
    summary = (
        "planner output failed the shape check on " + ", ".join(lanes)
        if lanes
        else "planner output failed the shape check on the planner chain"
    )
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": alias,
        "retryable": True,
        "strategy": "resume",
        "from_node": None,
        "needs_change": {
            "kind": "lane",
            "summary": summary,
            "detail": detail,
            "lane": lanes[0] if lanes else "",
            "alias": alias,
            "provider": provider,
            "error_kind": "shape",
            "nodes": [],
            # Deliberately empty: a lane suggestion here would auto-switch to
            # another lane that already failed the same shape check.
            "suggestions": [],
            "code": False,
        },
        "notes": [],
        # No command: with an empty ``suggestions`` list there is no
        # ``--lane`` pin to satisfy the ack-change gate, so a
        # ``recover ... --strategy resume`` here would be refused exactly like
        # the hint that audit finding f:dd749eebaa records (RBF-11 case b is
        # "retry the plan", which the board's retry action synthesises).
        "command": "",
        "computed_at": _now_iso(),
    }


def _run_node_events(home: Path, run_id: str) -> list[dict[str, Any]] | None:
    """This run's ``run_events`` rows shaped for ``task_state._failing_node``.

    The rows carry ``event_type`` and ``payload_json`` for the shared
    ``_failing_node`` walk, plus ``created_at`` and ``rowid`` so a caller that
    must not trust the event-id order (``_case_interrupted``) can re-sort into
    true *insertion* order. ``rowid`` is the table's hidden monotonic key — the
    ``event_id`` PRIMARY KEY is TEXT, so ``run_events`` is a plain rowid table
    (``db/migrations/0016``) and rows are committed in emission order.

    ``None`` when the DB / table / query is unavailable — the caller then
    declines to classify rather than asserting a "no node failed" it cannot
    actually see.
    """
    try:
        db = db_for(home)
    except Exception:  # noqa: BLE001 — missing state.db: never raise
        return None
    try:
        if not db.has_table("run_events"):
            return None
        rows = db.rows(
            "SELECT event_type, payload_json, created_at, rowid AS rid "
            "FROM run_events WHERE run_id = ? "
            "ORDER BY created_at ASC, event_id ASC",
            (run_id,),
        )
    except Exception:  # noqa: BLE001 — schema drift: never raise
        return None
    return [
        {
            "event_type": r.get("event_type"),
            "payload_json": r.get("payload_json"),
            "created_at": r.get("created_at"),
            "rowid": r.get("rid"),
        }
        for r in rows
    ]


def _first_verifier_node(nodes: list[dict[str, Any]],
                         edges: list[dict[str, Any]]) -> str:
    """The verifier node a withheld re-verify should re-enter at.

    The ``test`` verifier when the recipe declares one — it is what PROVES the
    ``target`` level, the level the publisher withholds on
    (``verifier_test.json`` → ``target``) — else the first ``type: verifier``
    node in topo order. ``""`` when the recipe declares no verifier.
    """
    by_name = {str(n.get("name")): n for n in nodes if n.get("name")}
    order = [
        name for name in _topo_order(nodes, edges)
        if str((by_name.get(name) or {}).get("type") or "") == "verifier"
    ]
    if not order:
        return ""
    for name in order:
        ref = str((by_name.get(name) or {}).get("verifier_ref") or "")
        if Path(ref).stem == "test":
            return name
    return order[0]


def _case_withheld(home: Path, run_dir: Path, run_id: str,
                   recipe: str) -> dict[str, Any] | None:
    """Case 1.5 — a withheld publish is retryable; re-verifying is the whole fix.

    The run did all its work and the publisher abstained (a level was not
    PROVEN) with no node failing, so the hint is ``strategy: verify`` from the
    recipe's ``test`` verifier. ``needs_change`` stays ``None``: nothing must
    change before a re-verify, and a ``kind``-bearing hint would be refused by
    the ``needs_change`` gate in ``recover`` (``planner``) and ``board retry``
    unless the operator passed ``--ack-change`` — the dead end this case
    removes. Declines on: no ``abstain`` level report, a REFUTED level (the
    failed rule owns that), a failing node, or an unreadable ``run_events``.
    """
    try:
        from mini_ork.acp.task_state import withheld_publish
    except Exception:  # noqa: BLE001 — task_state is optional; never block the hint
        return None
    events = _run_node_events(home, run_id)
    if events is None:
        # The lifecycle is unreadable: we cannot assert "no node failed", and a
        # withheld hint that hides a genuine failure is exactly the dead end
        # this case removes. Decline instead.
        return None
    levels = withheld_publish(run_dir, events)
    if levels is None:
        return None
    nodes, edges = _recipe_workflow(home, recipe)
    from_node = _first_verifier_node(nodes, edges)
    # The command must re-enter at the verifier that PROVES `target` (from_node);
    # a bare --strategy verify re-enters at the first verifier in topo order.
    command = _build_command("verify", run_id)
    if command and from_node:
        command += f" --from-node {from_node}"
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": None,
        "retryable": True,
        "strategy": "verify",
        "from_node": from_node,
        "needs_change": None,
        "notes": [
            f"Not published: {', '.join(levels)} unverified",
            "re-verify; publishes when every level is PROVEN or n/a",
        ],
        "command": command,
        "computed_at": _now_iso(),
    }


def _case_interrupted(home: Path, run_id: str) -> dict[str, Any] | None:
    """Case 1.6 — a node that STARTED and never ended is an interruption.

    A dispatcher that dies mid-node leaves a ``node_start`` with no matching
    ``node_end`` and a ``failed`` task row. That is not an unclassified failure:
    the cheap, correct retry is to re-run that node (``mini-ork recover <run>
    --strategy resume``).

    The walk must NOT trust the ``event_id`` order. ``created_at`` has
    one-second resolution (:mod:`mini_ork.observability.node_events` writes
    ``int(time.time())``) and the id is ``evt-<event_type>-<node>-<ns>-<pid>``,
    so within one second every ``evt-node_end-…`` sorts before every
    ``evt-node_start-…``. Read in that order a same-second start/end pair comes
    back end-first, and the node then looks open forever — a genuine failure
    gets reported as "interrupted during <node>". Two order-free rules replace
    the raw walk:

      * a node is OPEN iff it has more ``node_start`` rows than ``node_end``
        rows — counts, not sequence, so a same-second start/end pair is closed
        whichever way the rows are read;
      * the failing-end veto, and the pick of "the node that started last",
        both use *insertion* order (``created_at`` then ``rowid`` — the same
        ordering the workflow viewer uses, ``web/repositories.py``).

    A node the reaper closed with the synthetic ``interrupted`` marker stays
    interrupted until a fresh ``node_start`` re-opens it: a real ``node_end``
    that arrives *after* that marker and before any later start — the orphaned
    worker finishing late, which the kill/reap never reached because only the
    dispatcher's pid was signalled — is the tail of the same unfinished attempt
    and does not close the node. A restarted node is unaffected: its new
    ``node_start`` bumps ``latest_start_seq`` past the marker, so the guard no
    longer suppresses its ends. Without that rule the late end cancels the
    interruption and the run falls through to case 5 ("Failed at <a node that
    succeeded>; cause not classified").

    Declines — returns ``None`` — when ``run_events`` is unreadable, when every
    started node also ended (a genuine failure owns the run, and its own case
    must fire), or when a failing ``node_end`` was emitted after the chosen
    node's latest ``node_start``: a parallel batch that dies on one node (a 429
    dead lane, a REFUTED sibling) leaves its in-flight siblings with a dangling
    ``node_start``, and resuming the sibling would re-hit the same dead lane —
    the failed node's own case (lane / code) must classify it, not this one.
    """
    events = _run_node_events(home, run_id)
    if events is None:
        return None

    def _insertion_key(ev: dict[str, Any]) -> tuple[int, int]:
        try:
            created = int(ev.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0
        try:
            rid = int(ev.get("rowid") or 0)
        except (TypeError, ValueError):
            rid = 0
        return created, rid

    # Re-sort into insertion order. The shared read orders by ``event_id``, which
    # is exactly the ordering that breaks under one-second ``created_at``.
    ordered = sorted(events, key=_insertion_key)

    starts: dict[str, int] = {}
    ends: dict[str, int] = {}
    latest_start_seq: dict[str, int] = {}
    interrupted_seq: dict[str, int] = {}
    failing_end_seq: list[int] = []
    for seq, ev in enumerate(ordered):
        et = ev.get("event_type")
        if et not in ("node_start", "node_end"):
            continue
        try:
            payload = json.loads(ev.get("payload_json") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        nid = str(payload.get("node_id") or "")
        if not nid:
            continue
        if et == "node_start":
            starts[nid] = starts.get(nid, 0) + 1
            latest_start_seq[nid] = seq
        elif payload.get("interrupted") is True:
            # The synthetic ``node_end`` that ``board kill``, the run reaper
            # and ``recover`` write for a dead attempt
            # (``web.control._close_dangling_node_events``: verdict CRASH,
            # interrupted true). It records that the step never finished, so
            # it does not close the node — and we remember the moment, so a
            # later real end from the same attempt cannot close it either.
            interrupted_seq[nid] = seq
            continue
        elif interrupted_seq.get(nid, -1) > latest_start_seq.get(nid, -1):
            # A real ``node_end`` whose node was interrupted after its latest
            # start is the orphaned worker finishing late: the dispatcher was
            # killed (or the run reaped) mid-node, but the child process kept
            # running and wrote a genuine ``node_end`` — with a nonzero
            # ``duration_ms`` — into an already-terminal run. That end belongs
            # to the attempt the synthetic close already declared unfinished, so
            # it must not heal the node back to "ended" and hide the
            # interruption.
            continue
        else:
            ends[nid] = ends.get(nid, 0) + 1
            finish = str(payload.get("finish_reason") or "done")
            if finish not in _TERMINAL_OK_FINISH:
                failing_end_seq.append(seq)

    # Order-free openness: a node with more starts than ends is still in flight.
    # A ``node_end`` for a node that never started contributes only to ``ends``,
    # so a bare ``node_end`` can never invent an open node.
    open_nodes = [nid for nid, n in starts.items() if n > ends.get(nid, 0)]
    if not open_nodes:
        return None
    # The node that started LAST among those still open.
    node = max(open_nodes, key=lambda nid: latest_start_seq[nid])
    # A failure emitted AFTER this node's start means a sibling in the same
    # parallel batch died and left this node's ``node_start`` dangling. The run
    # did not stop mid-node — a genuine failure owns it, so defer to the
    # lane/code case. A failure BEFORE the start (an earlier round's
    # ``verdict_revise``) does not: the node was re-entered after it and the run
    # died in the re-run.
    if any(seq > latest_start_seq[node] for seq in failing_end_seq):
        return None
    run_dir = home / "runs" / run_id
    return {
        "version": HINT_VERSION,
        "run_id": run_id,
        "failed_node": node,
        "retryable": True,
        "strategy": "resume",
        "from_node": node,
        "needs_change": {
            "kind": "interrupted",
            "summary": (
                f"Interrupted during {node}: the run stopped before the step "
                "finished. Resume from it."
            ),
            "detail": _tail_log(run_dir, node),
            "evidence": "node_start without node_end",
        },
        "notes": [],
        "command": _build_command("resume", run_id),
        "computed_at": _now_iso(),
    }


def compute(home: Path, run_id: str) -> dict[str, Any] | None:
    """Pure read — return the retry hint for ``run_id`` or ``None``.

    ``None`` when the run is still in flight, has succeeded, or its run dir
    is gone. The 5-way classifier (first match wins) lives here; see the
    module docstring for the full rule set.
    """
    home = Path(home)
    card = _run_card(home, run_id)
    if card is None:
        return None
    status = str(card.get("status") or "")
    if status == "published":
        return None
    if status not in ("failed", "rolled_back"):
        return None
    recipe = str(card.get("recipe") or "")
    run_dir = home / "runs" / run_id
    if not run_dir.is_dir():
        return None

    # Case 1 — cost-pause sentinel
    if (run_dir / ".cost-pause").is_file():
        return _case_cost_pause(run_id)

    # Case 1.5 — a withheld publish. Evaluated BEFORE the reviewer/verifier
    # cases: every node passed and only the publisher abstained, so a stale
    # reviewer needs_revision artefact from an earlier revise round (or a
    # verifier artefact that merely reads UNVERIFIED) must not shadow it.
    withheld_hint = _case_withheld(home, run_dir, run_id, recipe)
    if withheld_hint is not None:
        return withheld_hint

    # Case 1.6 — a node that started and never ended is an interruption. This is
    # the run's most recent fact, so it is evaluated BEFORE the reviewer case: a
    # stale reviewer verdict from an earlier revise round must not shadow it
    # (the live bug — a run that died mid-implementer was reported as unclassified
    # while an older ``review-*.json`` still sat in the run dir).
    interrupted_hint = _case_interrupted(home, run_id)
    if interrupted_hint is not None:
        return interrupted_hint

    # Case 1.7 — the operator killed the run before it entered a node. Not a
    # failure; never auto-repaired.
    notes = _run_notes(home, run_id)
    stopped_hint = _case_stopped(notes, run_id)
    if stopped_hint is not None:
        return stopped_hint

    # The workflow's node names + edges, shared by every case below. When the
    # recipe cannot be resolved (a per-run synthesised recipe, a deleted engine
    # worktree) fall back to the nodes that actually ran, so artefact lookups
    # are not blind — ``([], [])`` here is what made a run report "Failed at ?".
    nodes, edges = _recipe_workflow(home, recipe)
    if not nodes:
        nodes = _nodes_from_events(home, run_id)

    # Case 1.75 — an implementer that stopped at a wall needs a person.
    blocked_hint = _case_blocked(home, run_dir, run_id)
    if blocked_hint is not None:
        return blocked_hint

    # Case 1.8 — a reviewer escalate is a person action, not a code revision.
    # It must run BEFORE the reviewer/verifier cases: ``escalate`` is
    # deliberately absent from ``_RETRY_VERDICTS``, so without this branch the
    # failing verifier wins and the hint blames the code (RBF-11 case a).
    escalated = _case_escalated(run_dir, run_id=run_id, home=home)
    if escalated is not None:
        return escalated

    # A reviewer that asked for a revision outranks any verifier outcome: the
    # change was judged wrong, so retrying it unchanged cannot help.
    review_name, failed_review = _failed_review(run_dir, nodes, edges)
    if failed_review is not None:
        code = _case_code(review_name, None, failed_review, run_id, sibling_hard_fail=None)
        if code is not None:
            return code

    failed_name, artifacts = _first_failed_node(run_dir, nodes, edges)
    verifier = artifacts.get("verifier") if isinstance(artifacts.get("verifier"), dict) else None
    review = artifacts.get("review") if isinstance(artifacts.get("review"), dict) else None

    # Case 2 — environment / unreachable precondition
    if isinstance(verifier, dict) and failed_name:
        env = _case_environment(run_dir, recipe, home, run_id, failed_name, verifier)
        if env is not None:
            return env

    # Case 3 — code revision needed. Look up the sibling hard-fail payload
    # up front so an UNVERIFIED target (case 2 filtered out) still surfaces
    # the REFUTED sibling's reason as the operator-facing detail.
    sibling_hard_fail = _find_other_verifier_hard_failed(
        run_dir, nodes, edges, failed_name or "",
    ) if failed_name else None
    code = _case_code(failed_name, verifier, review, run_id,
                      sibling_hard_fail=sibling_hard_fail)
    if code is not None:
        return code

    # Case 3.5 — a dead lane (quota/auth) on an LLM node. Runs BEFORE cases 4,
    # 4.5 and 5 so a quota failure surfaces as a lane switch, not a silent resume.
    lane_hint = _case_lane_unavailable(home, run_id, run_dir, recipe)
    if lane_hint is not None:
        return lane_hint

    # Case 4 — provider trouble on an LLM node
    trouble = _case_provider_trouble(home, run_id, run_dir, failed_name, verifier)
    if trouble is not None:
        return trouble

    # Case 4.5 — the run never started a node. Deliberately the last resort
    # before case 5: it is a statement about *absence*, so every case that has
    # something positive to say (a dead lane, an infra attempt) must win. A
    # plan-stage quota death also has zero ``node_start`` events, and its cause
    # is what the operator needs, not its emptiness.
    not_started = _case_not_started(home, run_dir, run_id, notes, nodes, edges)
    if not_started is not None:
        return not_started

    # Case 5 — unclassified. Surface the most recent failed LLM-node as the
    # best-effort label so the operator doesn't read a bare "?". The label must
    # prefer a node that has NOT finished ``done`` (done-node invariant) and
    # names the publisher when it abstained: see ``_last_unfinished_node``.
    _, fallback_node = _failure_class_for_any(home, run_id)
    if not fallback_node:
        fallback_node = _latest_impl_log_node(run_dir)
    fallback_node = _last_unfinished_node(home, run_id, run_dir, fallback_node)
    return _case_unknown(run_dir, failed_name, run_id, fallback_name=fallback_node)


def _cache_dependencies(home: Path, run_dir: Path) -> dict[str, int]:
    """Mtimes of every file/state the hint reads — cache is valid only when
    fresher than all of them.

    The on-disk mtimes alone are not enough: a fresh row in ``node_attempts``
    or a new ``run_profile.json`` write can flip a case-4 hint or change a
    case-2 ``from_node`` without touching any artefact file in the run dir.
    Both feed the cache invalidation so the IDE shell never serves a hint
    computed against stale state.
    """
    deps: dict[str, int] = {}
    if run_dir.is_dir():
        for pattern in (
            "verifier_*.json",
            "review-*.json",
            "impl-*.log",
            "blocked-*.md",
            # The level report and the landed marker both flip the withheld /
            # landed classification; without them a stale retry-hint.json would
            # survive a freshly written abstain verdict or landed.json.
            "verdict.json",
            "run-verdict.json",
            "landed.json",
        ):
            for path in run_dir.glob(pattern):
                try:
                    deps[f"{pattern}:{path.name}"] = path.stat().st_mtime_ns
                except OSError:
                    pass
        sentinel = run_dir / ".cost-pause"
        if sentinel.is_file():
            try:
                deps["sentinel:cost-pause"] = sentinel.stat().st_mtime_ns
            except OSError:
                pass
    # ``run_profile.json`` lives alongside the run dir (home/runs/<id>/..).
    profile = run_dir / "run_profile.json" if run_dir.is_dir() else None
    if profile is not None and profile.is_file():
        try:
            deps["run_profile.json"] = profile.stat().st_mtime_ns
        except OSError:
            pass
    # node_attempts can move without a corresponding file write — pull the
    # latest ended_at for the run and use that as a synthetic mtime.
    run_id = run_dir.name if run_dir.is_dir() else ""
    if run_id and home is not None:
        try:
            db = db_for(home)
            if db.has_table("node_attempts"):
                rows = db.rows(
                    "SELECT MAX(ended_at) AS last_ended FROM node_attempts "
                    "WHERE run_id = ?",
                    (run_id,),
                )
                if rows and rows[0].get("last_ended"):
                    # mtime_ns is a virtual second-precision synthetic — the
                    # cache file's own mtime_ns is real, and the comparison
                    # only needs a monotonic ordering.
                    deps["node_attempts:last_ended"] = int(
                        rows[0]["last_ended"]
                    ) * 1_000_000_000
        except Exception:  # noqa: BLE001 — missing state.db: never raise
            pass
    return deps


def load_or_compute(home: Path, run_id: str, *, write: bool = True) -> dict[str, Any] | None:
    """Cache-aware compute.

    Reads ``<run_dir>/retry-hint.json`` when it carries the current
    :data:`HINT_VERSION` and is newer than every file the hint depends on;
    otherwise calls :func:`compute` and, when ``write=True``, saves the result.
    When ``write=False``, the hint is never written into a real run dir — the
    IDE page uses that mode. The version check is what retires a hint written by
    an older rule set that the mtimes alone cannot date (see :data:`HINT_VERSION`).

    A non-terminal run status (executing, queued, …) short-circuits BEFORE the
    cache read so a relaunched run never returns the prior failed attempt's
    hint. The cache file is left in place — a status flip back to failed
    should still find the cached hint on the next call.
    """
    home = Path(home)
    run_dir = home / "runs" / run_id
    cached_path = _hint_path(home, run_id)
    current_status = _current_run_status(home, run_id)
    # Non-terminal ⇒ no hint, period. The run is in flight or was relaunched;
    # the cached hint from the prior failed attempt is no longer authoritative.
    # We intentionally do NOT unlink the cache: a status flip back to failed
    # should still find it on the next call.
    if current_status and current_status not in _TERMINAL_FAILED:
        return None
    deps = _cache_dependencies(home, run_dir)
    if cached_path.is_file() and deps:
        try:
            cache_mtime = cached_path.stat().st_mtime_ns
            if all(cache_mtime > m for m in deps.values() if m):
                data = json.loads(cached_path.read_text(encoding="utf-8"))
                if (isinstance(data, dict) and data.get("run_id") == run_id
                        and data.get("version") == HINT_VERSION):
                    # A status change since the hint was cached also invalidates
                    # the entry — the run may now be re-running on a different
                    # attempt's artifacts.
                    if current_status and data.get("status") != current_status:
                        pass  # fall through to recompute
                    else:
                        return data
                # A cached hint at an older ``version`` was written by different
                # rules — recompute rather than serve a stale classification.
                # This is what retires the mis-classified "strategy: none" hint
                # ``recover`` left on the live run after its abstain verdict.json.
        except (OSError, ValueError, TypeError):
            pass
    hint = compute(home, run_id)
    if hint is not None and write:
        # Stamp the current status onto the cache record so the next call can
        # spot a status change even when the on-disk mtimes have not moved.
        if current_status:
            hint["status"] = current_status
        try:
            cached_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(hint, indent=2), encoding="utf-8")
            tmp.replace(cached_path)
        except OSError:
            pass
    return hint