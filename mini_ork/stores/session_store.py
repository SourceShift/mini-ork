"""Durable session-transcript store for turn-level resume (durable-dag E4).

Design source: ``internal-docs/architecture/2026-07-15-durable-dag-resume-design.md`` §6.

The claude CLI keeps each conversation as a jsonl transcript under
``~/.claude/projects/<project-slug>/<session_id>.jsonl`` (the slug is the
absolute cwd with path separators turned into dashes). ``claude --resume
<session_id>`` replays that transcript to continue the SAME conversation at the
turn it stopped. But the transcript lives in the *worker's* home — if the
sandbox/worker dies, the transcript dies with it and ``--resume`` fails.

This module makes turn-resume survive that death:

  * ``persist_session(run_dir, session_id)`` copies the live transcript into
    the run dir (``<run_dir>/sessions/<session_id>.jsonl``) at checkpoint and
    on a recoverable failure, returning a portable ``session_ref``.
  * ``restore_session(run_dir, session_ref, session_id)`` copies it back into
    ``~/.claude/projects/<slug>/`` on a fresh sandbox BEFORE the resume, so the
    CLI finds the transcript it expects.
  * ``complete_run_transcript(run_dir, node_id)`` makes that persisted copy
    hold the node's COMPLETE call sequence before the publisher decides
    authorship from it (bug 54350 — see its docstring).

Everything is best-effort and fail-soft: a missing transcript returns ""/False
rather than raising, because turn-resume is a *continuation optimization* — if
it can't happen, the node re-runs from scratch (still correct, just not cheap).
``complete_run_transcript`` is fail-soft for the same reason, and fail-CLOSED in
the direction that matters: it only ever ADDS recorded calls.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

__all__ = [
    "claude_projects_dir",
    "project_slug",
    "find_session_jsonl",
    "persist_session",
    "restore_session",
    "complete_run_transcript",
]

_SESSIONS_SUBDIR = "sessions"
# ``dispatch.live_stream`` keeps the current sidecar segment plus the one it
# rotated aside under this suffix, so both are needed to see a session's first
# calls — which is exactly the window the publisher's replay was missing.
_LIVE_SEGMENT_SUFFIX = ".1"


def _log(msg: str) -> None:
    sys.stderr.write(f"session_store: {msg}\n")


def claude_projects_dir() -> Path:
    """``~/.claude/projects`` (honors ``CLAUDE_CONFIG_DIR`` when the CLI uses a
    non-default config home). The base for every per-project transcript dir."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(cfg) if cfg else Path(os.path.expanduser("~")) / ".claude"
    return base / "projects"


def project_slug(cwd: Optional[str] = None) -> str:
    """Claude's per-project dir name for an absolute cwd.

    Observed transform (e.g. ``/Volumes/docker-ssd/ps/mini-ork`` →
    ``-Volumes-docker-ssd-ps-mini-ork``): the absolute path with every path
    separator replaced by ``-``. We mirror that; ``find_session_jsonl`` also
    globs all project dirs as a fallback so an imperfect slug never blocks a
    lookup — only ``restore_session`` needs the exact slug (to pick a target),
    and there the current cwd is authoritative."""
    p = os.path.abspath(cwd or os.getcwd())
    return p.replace(os.sep, "-")


def find_session_jsonl(
    session_id: str, *, cwd: Optional[str] = None, projects_dir: Optional[Path] = None
) -> Optional[Path]:
    """Locate the live transcript for ``session_id``.

    Looks up by ``session_id`` first across every project dir (the
    provider-session-id keying — covers a remote proc whose cwd slug
    differs from the local cwd, kickoff remote-nodes-10 §5). Falls back
    to the cwd-derived project dir only when no global hit exists, so
    the local cwd path remains a usable target for ``restore_session``.

    Returns None if no transcript file exists."""
    if not session_id:
        return None
    base = projects_dir or claude_projects_dir()
    if not base.is_dir():
        return None
    # 1. provider-session-id lookup: globs every project dir so a remote
    # transcript (whose slug differs from the local cwd) is found in
    # one round-trip. Single-file match: the first hit wins.
    try:
        for hit in base.glob(f"*/{session_id}.jsonl"):
            if hit.is_file():
                return hit
    except OSError as e:
        _log(f"glob failed under {base}: {e}")
    # 2. cwd-derived project dir (legacy fallback). The glob above already
    # covers this path on most filesystems; this branch survives a base
    # directory where the per-slug dir is not yet populated (e.g. the
    # mirror hasn't run yet but ``restore_session`` is racing the next
    # spawn).
    direct = base / project_slug(cwd) / f"{session_id}.jsonl"
    if direct.is_file():
        return direct
    return None


def persist_session(
    run_dir: str, session_id: str, *, cwd: Optional[str] = None,
    projects_dir: Optional[Path] = None,
) -> str:
    """Copy the live transcript into the run dir. Returns a portable
    ``session_ref`` (``sessions/<session_id>.jsonl``, relative to run_dir) on
    success, or "" if there is nothing to persist. Never raises."""
    if not run_dir or not session_id:
        return ""
    src = find_session_jsonl(session_id, cwd=cwd, projects_dir=projects_dir)
    if src is None:
        return ""
    rel = os.path.join(_SESSIONS_SUBDIR, f"{session_id}.jsonl")
    dst = Path(run_dir) / rel
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as e:
        _log(f"persist_session: copy {src} -> {dst} failed: {e}")
        return ""
    return rel


def restore_session(
    run_dir: str, session_ref: str, session_id: str, *, cwd: Optional[str] = None,
    projects_dir: Optional[Path] = None,
) -> bool:
    """Copy a persisted transcript back into ``~/.claude/projects/<slug>/`` so
    ``claude --resume <session_id>`` finds it on a fresh sandbox. The target
    project dir is derived from the CURRENT cwd (where the resume runs).
    Returns True on success. Never raises.

    Idempotent: if a live transcript already exists for the session, this is a
    no-op success (the sandbox never died)."""
    if not run_dir or not session_ref or not session_id:
        return False
    # already live → nothing to restore
    if find_session_jsonl(session_id, cwd=cwd, projects_dir=projects_dir) is not None:
        return True
    src = Path(run_dir) / session_ref
    if not src.is_file():
        _log(f"restore_session: persisted transcript missing: {src}")
        return False
    base = projects_dir or claude_projects_dir()
    dst_dir = base / project_slug(cwd)
    dst = dst_dir / f"{session_id}.jsonl"
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as e:
        _log(f"restore_session: copy {src} -> {dst} failed: {e}")
        return False
    return True


# ── completeness of the persisted transcript (publisher attribution) ────────


def _safe_node(node_id: str) -> str:
    """The sidecar's node id, sanitized exactly as ``dispatch.providers`` does.

    ``_attach_isolation`` writes ``agent-<safe_node>.live.jsonl`` with every
    character outside ``[A-Za-z0-9._-]`` replaced by ``_``; mirroring the rule
    (rather than assuming the id is plain) keeps the lookup pointed at the file
    the dispatcher actually wrote.
    """
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in node_id)


def _json_records(path: str | os.PathLike[str]) -> list:
    """Parsed records of a JSONL file, in file order (unparsable lines skipped).

    A half-written trailing line is ordinary for a transcript copied while the
    CLI was still appending, so a bad line is dropped rather than failing the
    whole read.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    records = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def _content_blocks(record: object):
    """Content blocks of one transcript record, in either frame.

    Mirrors the frame contract the publisher's resolver reads
    (``publisher_authored_patch._content_blocks``): the SDK transcript record
    (``{"type": "assistant", "message": {"content": [...]}}``) and the live
    sidecar wrapper (``{"seq", "stream", "t", "line": "<raw stdout json>"}``).
    Only tool-CALL IDENTITY is taken from these blocks, so a frame this reader
    does not understand yields no ids and the caller keeps the evidence it
    already has — it can never invent a call.
    """
    if not isinstance(record, dict):
        return
    inner = record.get("line")
    if isinstance(inner, str):
        try:
            nested = json.loads(inner)
        except ValueError:
            return
        yield from _content_blocks(nested)
        return
    message = record.get("message")
    blocks = message.get("content") if isinstance(message, dict) else record.get("content")
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict):
                yield block


def _tool_call_ids(records) -> list[str]:
    """The ordered, DEDUPED ids of the tool calls a record stream holds.

    A CLI transcript re-embeds a call in its ``api-request-blob`` records, so
    the raw stream can name the same call twice. Identity is the call id: the
    second sighting is the same operation, and counting it twice would make a
    duplicated stream look "richer" than the complete one and would replay the
    call a second time.
    """
    ids: list[str] = []
    seen: set[str] = set()
    for record in records:
        for block in _content_blocks(record):
            if block.get("type") == "tool_use":
                tid = block.get("id")
                if isinstance(tid, str) and tid and tid not in seen:
                    seen.add(tid)
                    ids.append(tid)
    return ids


def _without_replayed_calls(records) -> list:
    """Drop records that only re-embed tool calls an earlier record already holds.

    The CLI's transcript writes each call twice: the real ``assistant`` record,
    then an ``api-request-blob`` record that repeats the same message (and its
    ``tool_use`` blocks). The resolver reads a transcript linearly and would
    replay the call twice — a ``replace_all`` Edit would apply twice and a plain
    Edit would fail on an old_string the first application consumed, which is
    reported as a peer edit. A record that introduces at least one NEW call is
    kept whole (its other blocks are conversation content, not calls); a record
    whose calls were all seen before is dropped.
    """
    seen: set[str] = set()
    kept: list = []
    for record in records:
        ids = [block.get("id") for block in _content_blocks(record)
               if block.get("type") == "tool_use"]
        ids = [tid for tid in ids if isinstance(tid, str) and tid]
        if ids and all(tid in seen for tid in ids):
            continue
        seen.update(ids)
        kept.append(record)
    return kept


def _is_subsequence(small: list[str], big: list[str]) -> bool:
    """True when *small* is an ordered subsequence of *big*."""
    seen = iter(big)
    return all(tid in seen for tid in small)


def _extends(existing: list[str], candidate: list[str]) -> bool:
    """True when *candidate* strictly extends *existing* without dropping calls.

    ``existing`` must be an ordered subsequence of ``candidate``, which may then
    only ADD the calls the snapshot never recorded. A candidate that fails this
    test leaves the snapshot alone: a shorter or differently-ordered record can
    never erase evidence the run dir already holds.
    """
    if not existing:
        return bool(candidate)
    return len(candidate) > len(existing) and _is_subsequence(existing, candidate)


def _is_session_start(record: object) -> bool:
    """True when *record* is a session stream's first event (the CLI's init)."""
    return (isinstance(record, dict) and record.get("type") == "system"
            and record.get("subtype") == "init")


def _sidecar_records(run_dir: str, node_id: str) -> list:
    """The node's own sidecar records, in file order, across both segments.

    ``dispatch.live_stream`` keeps the current segment plus the one it rotated
    aside, so the joined pair is the node's own transport log. Only the records
    are returned — the caller decides which session they belong to.
    """
    base = os.path.join(run_dir, f"agent-{_safe_node(node_id)}.live.jsonl")
    records: list = []
    for path in (base + _LIVE_SEGMENT_SUFFIX, base):
        for wrapper in _json_records(path):
            inner = wrapper.get("line") if isinstance(wrapper, dict) else None
            if not isinstance(inner, str):
                continue
            try:
                record = json.loads(inner)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def _sidecar_session_ids(run_dir: str, node_id: str, records=None) -> list[str]:
    """The session ids the node's own sidecar recorded, in the order they began.

    A retried node appends a SECOND session to the same sidecar, so this is a
    history rather than a set: the LAST entry is the node's current attempt.
    The ids come from the transport records themselves, which every provider
    frame carries. ``records`` is the already-parsed sidecar, so a caller that
    needs ids AND per-session records parses the (large) sidecar once.
    """
    ids: list[str] = []
    for record in (_sidecar_records(run_dir, node_id) if records is None else records):
        owner = record.get("session_id") or record.get("sessionId")
        if isinstance(owner, str) and owner and owner not in ids:
            ids.append(owner)
    return ids


def _live_records(run_dir: str, node_id: str, session_id: str, records=None) -> list:
    """The node's own recorded calls from its live-sidecar segments, or ``[]``.

    ``dispatch.live_stream`` keeps the current segment plus the one it rotated
    aside (``<path>.1``), so the session's FIRST calls live in the rotated file
    whenever the byte budget was spent mid-node. Each wrapper's ``line`` field
    is the raw transport line — the same SDK record the persisted transcript
    holds — so the joined ``.1`` + current sequence is a transcript in the frame
    the resolver already parses.

    Records are filtered to ``session_id``: a retried node appends a SECOND
    session's calls to the same sidecar, and one attempt's stream must be read
    as a unit. A record that carries no session id is kept only after that
    session's first owned record and before the next session's: it belongs to
    the stream it sits in, and assigning it to every session would replay a
    call twice once attempts are chained. The CALLER decides the attempt order
    (:func:`complete_run_transcript` chains them oldest first; the resolver's
    final-content equality decides whether the chain holds).

    Returns ``[]`` unless the session's own earliest surviving event STARTS it
    — an init event before any call. Three rotations would have dropped the
    head, and handing the resolver a transcript that begins mid-session is
    worse than handing it none: the replay would stop at an intermediate state,
    the resolver's first candidate would then "prove" a peer edit, and its
    chain fallback (which could still reconcile) would never run. No head, no
    reconstruction.

    ``records`` is the already-parsed sidecar (:func:`_sidecar_records`), so a
    caller that reads several sessions parses the large file once.
    """
    kept: list = []
    first: object = None
    current = ""
    for record in (_sidecar_records(run_dir, node_id) if records is None else records):
        owner = record.get("session_id") or record.get("sessionId")
        if isinstance(owner, str) and owner:
            current = owner
            # The session's OWN first event decides whether the head survived.
            # A record that names no session belongs to the stream it sits in
            # and must not stand in for the session's head.
            if owner == session_id and first is None:
                first = record
        if current != session_id:
            continue
        kept.append(record)
    if not _is_session_start(first):
        return []
    return kept


def _write_records(dst: Path, records) -> bool:
    """Write *records* to *dst* through a temp file; False when unwritable.

    Atomic on purpose: a half-written transcript would be replayed by the
    publisher as if the run had stopped mid-call.
    """
    tmp: str | None = None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=dst.name + ".", dir=str(dst.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record) + "\n")
        os.replace(tmp, dst)
        return True
    except OSError as e:
        _log(f"complete_run_transcript: write {dst} failed: {e}")
        return False
    finally:
        # The scratch file is gone after a successful ``os.replace``; any
        # leftover means the write failed. Cleaning it must not raise out of a
        # function whose callers are told it never raises.
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _safe_session_id(sid: str) -> bool:
    """Whether *sid* may be used to build a path under ``sessions/``.

    The pointer and the sidecar's own records both supply ids, and this module
    WRITES the path it builds from them — so an id must be one plain filename
    component, with no glob metacharacter that ``find_session_jsonl``'s
    ``*/<sid>.jsonl`` glob could expand into some other transcript.
    """
    if not sid or sid != os.path.basename(sid) or sid in {".", ".."}:
        return False
    return not any(ch in sid for ch in "*?[]")


def _session_records(run_dir: str, node_id: str, session_id: str, records=None) -> list:
    """One session's records: the richer of the CLI transcript and the sidecar.

    The CLI transcript under ``~/.claude/projects`` is the session's
    authoritative record — byte-exact, and complete even when the sidecar
    rotated its head away or the provider stream is gone. It can be SHORTER than
    the sidecar when the CLI was killed before flushing, so the source with more
    (deduped) tool calls wins; on a tie the CLI's record does. The sidecar is
    used only when the session's own earliest surviving event genuinely starts
    it (see :func:`_live_records`).
    """
    live = find_session_jsonl(session_id)
    live_records = _json_records(live) if live is not None else []
    # The lookup is a glob; trust the file only when the records inside name the
    # session we asked for. A pointer clobbered to another session's id must not
    # import that session's calls into this node's transcript.
    owners = {record.get("session_id") or record.get("sessionId")
              for record in live_records if isinstance(record, dict)}
    if owners - {"", None, session_id}:
        live_records = []
    sidecar = _live_records(run_dir, node_id, session_id, records)
    if len(_tool_call_ids(live_records)) >= len(_tool_call_ids(sidecar)):
        return _without_replayed_calls(live_records)
    return _without_replayed_calls(sidecar)


def _session_chain(run_dir: str, node_id: str, latest_sid: str) -> list:
    """The node's attempts' records, oldest first, as one transcript.

    A retried node is a CHAIN of sessions: each attempt edits the tree the
    previous one left. Completing only the newest (or the richest) attempt hands
    the resolver that attempt's intermediate state, which it reports as a peer
    edit — bug 54350's second shape, and exactly what happened to this change's
    own run. Chaining is the faithful reconstruction: every record is a call the
    node itself made, in the order it made it, and the resolver's final-content
    equality — not this function — decides whether the chain accounts for the
    tree. A call the chain cannot explain (an engine rollback the node never
    recorded) leaves that mismatch visible and the publish withheld, as before.

    The sidecar's order is first-appearance, i.e. chronological. ``latest_sid``
    (the pointer's session) is appended last when the sidecar lost it entirely:
    the pointer names the node's CURRENT attempt, so it belongs at the end.
    """
    order: list[str] = []
    sidecar = _sidecar_records(run_dir, node_id)
    for sid in _sidecar_session_ids(run_dir, node_id, sidecar):
        if _safe_session_id(sid) and sid not in order:
            order.append(sid)
    if _safe_session_id(latest_sid) and latest_sid not in order:
        order.append(latest_sid)
    chain: list = []
    for sid in order:
        chain.extend(_session_records(run_dir, node_id, sid, sidecar))
    return chain


def complete_run_transcript(run_dir: str, node_id: str, session_id: str = "") -> str:
    """Make the persisted transcript hold the node's COMPLETE call sequence.

    Returns the written ``session_ref`` (``sessions/<sid>.jsonl``) or ``""`` when
    there was nothing to add. Never raises.

    Why this exists (bug 54350, run-vf-e2e-20261205223514 ``test_stats.py``):
    the publisher decides authorship by replaying the implementer's recorded
    Write/Edit calls (``mini_ork.cli.publisher_authored_patch``). Its first
    candidate is ``sessions/<sid>.jsonl``, which this module writes at CHECKPOINT
    and recovery time — a snapshot taken mid-node stops at the calls recorded up
    to that checkpoint. Its second candidate is the live sidecar, which the
    resolver skips ENTIRELY once it has rotated (a rotated sidecar no longer
    holds the session's first calls). With those two, a run that wrote a file,
    checkpointed, then edited it again replayed to an INTERMEDIATE state; the
    difference from the tree was reported as "a peer edited it inside the run's
    window", and a wholly run-owned change was withheld even though every
    verification level was proven.

    So before attribution, the run's own record is completed from the records the
    run itself produced: for every attempt the node made, the CLI's live
    transcript when it still exists, else the run dir's head-checked sidecar
    segments. Nothing is inferred from the tree, the level vector, or the
    reviewer's verdict, and the resolver's final-content equality is untouched.

    The pointer that names the implementer's session is a single mutable file,
    and anything running with ``MINI_ORK_RUN_DIR`` in its environment can
    rewrite it (this repo's own test suite does). When it names a session the
    run holds no record of, the resolver's first candidate does not exist at
    all — so the node's OWN sidecar supplies the sessions it actually ran, and
    the completed chain is written under the id the resolver reads first.

    Fail-closed in the only direction that can matter: the chain is written only
    when its calls strictly extend the ones the target file already records — a
    source can add evidence, never drop or reorder it — and a session is used
    only when its own earliest surviving event genuinely STARTS it (a transcript
    that begins mid-session would replay to an intermediate state, which the
    resolver reports as a peer edit). No complete evidence, no write.
    """
    if not run_dir or not node_id:
        return ""
    run_dir = str(run_dir)
    sid = (session_id or "").strip()
    if not sid:
        pointer = Path(run_dir) / ".sessions" / f"{_safe_node(node_id)}.session"
        try:
            sid = pointer.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    # The pointer is agent-writable (the implementer owns files under the run
    # dir), and this function WRITES the path it builds from it.
    if not _safe_session_id(sid):
        _log(f"complete_run_transcript: refusing session id {sid!r}")
        return ""

    dst = Path(run_dir) / _SESSIONS_SUBDIR / f"{sid}.jsonl"

    chain = _session_chain(run_dir, node_id, sid)
    chain_ids = _tool_call_ids(chain)
    if not chain_ids:
        return ""

    # The completion goes where the resolver looks FIRST (the file the pointer
    # names). A second transcript carrying the same calls would be replayed a
    # second time by the resolver's sessions fallback.
    target_ids = _tool_call_ids(_json_records(dst))
    if target_ids and not _is_subsequence(target_ids, chain_ids):
        # The persisted file records calls this chain does not hold (another
        # node's session, or a source the run no longer has). Appending would
        # replay foreign calls as the implementer's — refuse and leave it alone.
        _log("complete_run_transcript: persisted transcript holds calls the "
             f"chain does not; leaving {dst.name} untouched")
        return ""
    if not _extends(target_ids, chain_ids):
        return ""
    if not _write_records(dst, chain):
        return ""
    return os.path.join(_SESSIONS_SUBDIR, dst.name)
