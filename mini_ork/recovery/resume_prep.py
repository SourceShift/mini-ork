"""Turn-resume preparation for a recovered node (durable-dag E4).

Design source: ``internal-docs/architecture/2026-07-15-durable-dag-resume-design.md`` §6.

This is the bridge between the durable state (E1's ``node_checkpoints.session_ref``
+ the persisted transcript) and the dispatch layer's ``--resume`` gate
(``MO_RESUME_SESSION_ID`` in providers.dispatch_model). Before a recovery
re-dispatches a claude-lane node that stopped mid-conversation, call
``prepare_node_resume``: it reads the node's last attempt's session id +
persisted transcript ref, restores the transcript into the (possibly fresh)
sandbox's claude home, and returns the session id to export.

It is a *continuation optimization*, never a correctness dependency: if there
is no session id, no persisted transcript, or the restore fails, it returns ""
and the node re-runs from scratch (E1/E2 already guarantee that is safe).

codex/gemini lanes: these run their own session model and do not use the
claude transcript store — ``prepare_node_resume`` returns "" for them, so the
recovery falls back to node-level resume (documented, not faked).

``prepare_round_resume`` is the same continuation for a **revise round** rather
than a recovery. A revise round re-dispatches the same node against the same
target with a delta-sized instruction, and the implementer prompt deliberately
drops the first attempt's background to avoid re-paying for it. That slimming is
only correct if the lane still holds the background — which it does exactly when
the next attempt continues the previous attempt's conversation. The id comes
from the per-node sidecar the dispatcher writes on every attempt
(``<run_dir>/.sessions/<node_id>.session``), so it works for a *failed* attempt
too; durable ``node_attempts`` rows only exist for successful ones.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from typing import Optional

__all__ = ["node_session_ref", "prepare_node_resume", "prepare_round_resume"]

# Lanes that route through the claude binary share the transcript store and can
# turn-resume; codex/gemini have their own session model → node-level resume
# only (excluded in prepare_node_resume). Kept as documentation of the split.
CLAUDE_LANES = frozenset({"opus", "sonnet", "kimi", "minimax", "glm"})

_BUSY_MS = 5000


def _log(msg: str) -> None:
    sys.stderr.write(f"resume_prep: {msg}\n")


def node_session_ref(db: str, run_id: str, node_id: str) -> tuple[str, str]:
    """Return ``(provider_session_id, session_ref)`` for a node's most recent
    attempt, or ("", "") if none is recorded.

    ``provider_session_id`` comes from ``node_attempts`` (latest attempt);
    ``session_ref`` from ``node_checkpoints`` (the persisted transcript path,
    relative to the run dir). Both are needed to resume: the id names the
    conversation, the ref is the transcript to restore."""
    if not db or not run_id or not node_id or not os.path.isfile(db):
        return ("", "")
    try:
        con = sqlite3.connect(db, timeout=_BUSY_MS / 1000)
        con.execute(f"PRAGMA busy_timeout={_BUSY_MS}")
        try:
            ref_row = con.execute(
                "SELECT session_ref FROM node_checkpoints WHERE run_id=? AND node_id=?",
                (run_id, node_id),
            ).fetchone()
            sid_row = con.execute(
                "SELECT provider_session_id FROM node_attempts "
                "WHERE run_id=? AND node_id=? AND provider_session_id IS NOT NULL "
                "ORDER BY attempt_no DESC LIMIT 1",
                (run_id, node_id),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        _log(f"node_session_ref: {e}")
        return ("", "")
    session_ref = (ref_row[0] if ref_row and ref_row[0] else "") or ""
    session_id = (sid_row[0] if sid_row and sid_row[0] else "") or ""
    return (session_id, session_ref)


def _artifact_discarded(run_dir: str) -> bool:
    """Whether a rollback left a discarded artifact in this run dir.

    A rejected synthesis is kept as ``<stem>.rejected<suffix>`` (M2-2a). That
    document argued a conclusion the run then rejected, so the conversation
    which produced it describes a world that no longer exists — resuming it
    would re-enter the same conclusion with the contradiction quietly repaired.

    Non-recursive on purpose: a run dir is flat, and matching deeper would let
    an unrelated file in a nested scratch directory force cold starts. Never
    raises — a resume decision must not become the thing that fails.
    """
    if not run_dir:
        return False
    try:
        names = os.listdir(run_dir)
    except Exception:  # noqa: BLE001 — an unreadable run dir means "not discarded"
        return False
    return any(".rejected." in name for name in names)


def prepare_node_resume(
    db: str,
    run_id: str,
    node_id: str,
    *,
    run_dir: str,
    model: str = "",
    cwd: Optional[str] = None,
) -> str:
    """Restore a node's transcript and return the session id to `--resume`.

    Steps:
      1. codex/gemini (non-claude lanes) → return "" (node-level resume).
      2. read the node's (session_id, session_ref) from durable state.
      3. restore the persisted transcript into ~/.claude/projects/<slug>/ so a
         fresh sandbox's `claude --resume <id>` finds it.
      4. return the session id on success, "" otherwise (→ re-run from scratch).

    The caller exports the return value as ``MO_RESUME_SESSION_ID`` before
    dispatching the node; providers.dispatch_model turns that into
    ``claude --resume <id>``.
    """
    # codex/gemini run their own session model → node-level resume only. Match
    # tolerant of lane suffixes (e.g. "codex_lens"). Every other lane is
    # claude-family; the actual `claude`-only rewrite is enforced downstream by
    # providers.apply_resume, so proceeding here for an unrecognized lane is
    # safe (a non-claude command is left unchanged).
    norm = (model or "").split("_")[0]
    if norm in {"codex", "gemini"}:
        return ""
    if _artifact_discarded(run_dir):
        _log(f"prepare_node_resume: {run_id}/{node_id}: run dir carries a "
             "discarded artifact — starting clean instead of resuming")
        return ""
    session_id, session_ref = node_session_ref(db, run_id, node_id)
    if not session_id:
        return ""
    if not session_ref:
        # We know the conversation id but never persisted the transcript; a
        # resume would only work if the transcript still lives in the current
        # home. Let the dispatch layer try — return the id.
        return session_id
    try:
        from mini_ork.stores.session_store import restore_session  # lazy
        ok = restore_session(run_dir, session_ref, session_id, cwd=cwd)
    except Exception as e:  # noqa: BLE001 — best-effort
        _log(f"prepare_node_resume: restore errored ({e})")
        return ""
    return session_id if ok else ""


def prepare_round_resume(
    run_dir: str,
    node_id: str,
    *,
    model: str = "",
    cwd: Optional[str] = None,
) -> str:
    """Return the previous attempt's session id for a **revise round**, or "".

    Same continuation as :func:`prepare_node_resume`, different source: a revise
    round has no durable ``node_attempts`` row for the attempt that failed, but
    the dispatcher stashes every attempt's session id in
    ``<run_dir>/.sessions/<node_id>.session``. This reads that sidecar, persists
    the live transcript into the run dir (so a later round can still resume if
    the run moves to a fresh home), restores it if the current home lost it, and
    returns the id only when the transcript is actually resolvable — a resume the
    lane cannot honour would fail the node, which is worse than a cold start.

    Never raises; "" means "run the round from scratch", which is always safe.
    """
    # codex/gemini run their own session model (same split as recovery). Every
    # other lane is claude-family; providers.apply_resume leaves a non-claude
    # command untouched, so this exclusion is an optimization, not a guard.
    if (model or "").split("_")[0] in {"codex", "gemini"}:
        return ""
    if not run_dir or not node_id:
        return ""
    if _artifact_discarded(run_dir):
        _log(f"prepare_round_resume: {node_id}: run dir carries a discarded "
             "artifact — starting the round clean instead of resuming")
        return ""
    try:
        session_id = open(
            os.path.join(run_dir, ".sessions", f"{node_id}.session"), encoding="utf-8"
        ).read().strip()
    except OSError:
        return ""
    if not session_id:
        return ""
    try:
        from mini_ork.stores.session_store import persist_session, restore_session  # lazy

        # Capture the live transcript first: at this point it is the previous
        # round's, so persisting here is what makes round N+2 resumable even
        # after the run dir moves or the claude home is rebuilt.
        ref = persist_session(run_dir, session_id, cwd=cwd)
        if not ref:
            return ""
        ok = restore_session(run_dir, ref, session_id, cwd=cwd)
    except Exception as e:  # noqa: BLE001 — resume is best-effort
        _log(f"prepare_round_resume: {e}")
        return ""
    return session_id if ok else ""
