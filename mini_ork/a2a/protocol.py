"""Pure A2A protocol shaping: parts, task states and response envelopes.

Nothing in this module touches the home directory, a database or the network.
Every decision about *what an A2A response looks like* lives here so it can be
exercised without a server, while the routes module owns the seams (launching a
run, reading a run row, stopping a run, the caller's locality).

Both A2A dialects are shaped here:

* **v1.0** — ``SendMessage`` returns ``{"task": <Task>}``; ``GetTask`` and
  ``CancelTask`` return the ``Task`` itself. States are the upper-case
  ``TASK_STATE_*`` enum and parts carry no ``kind``.
* **v0.3** — every result is the ``Task`` itself with ``kind: "task"``; states
  are lower-case and parts carry ``kind: "text"`` / ``kind: "data"``.

The dialect is chosen from the method alias the caller used, never from the
request *body*: ``message/send``, ``tasks/get`` and ``tasks/cancel`` select
v0.3, while ``SendMessage``, ``GetTask`` and ``CancelTask`` select v1.0.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from mini_ork import run_status

# ── JSON-RPC error codes ─────────────────────────────────────────────────────

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
UNSUPPORTED_OPERATION = -32004
CONTENT_TYPE_NOT_SUPPORTED = -32005
VERSION_NOT_SUPPORTED = -32009

# ── v1.0 task states ─────────────────────────────────────────────────────────

TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_REJECTED = "TASK_STATE_REJECTED"

#: v1.0 state → the v0.3 lowercase spelling of the same state.
_V03_STATE = {
    TASK_STATE_SUBMITTED: "submitted",
    TASK_STATE_WORKING: "working",
    TASK_STATE_INPUT_REQUIRED: "input-required",
    TASK_STATE_COMPLETED: "completed",
    TASK_STATE_FAILED: "failed",
    TASK_STATE_CANCELED: "canceled",
    TASK_STATE_REJECTED: "rejected",
}

#: States in which a task has finished and can no longer be canceled.
_TERMINAL_TASK_STATES = frozenset(
    {TASK_STATE_COMPLETED, TASK_STATE_FAILED, TASK_STATE_CANCELED}
)


class ProtocolError(Exception):
    """A JSON-RPC level rejection carrying the A2A error code to return."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ── envelopes ────────────────────────────────────────────────────────────────


def error_envelope(rpc_id: Any, code: int, message: str) -> dict:
    """A JSON-RPC error response body (HTTP 200; the error is in the envelope)."""
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": message},
    }


def result_envelope(rpc_id: Any, result: Any) -> dict:
    """A JSON-RPC success response body."""
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


# ── incoming parts → kickoff text ────────────────────────────────────────────


def join_parts(parts: Any) -> str:
    """Join an incoming message's parts into one kickoff string.

    Text parts (v1.0 ``{"text": ...}`` or v0.3 ``{"kind": "text", ...}``) are
    joined with a blank line. A data part is appended as a fenced ``json`` code
    block. Any other part (file, url, raw) is rejected with -32005, because a
    recipe run takes markdown text, not an opaque binary blob.
    """
    if not isinstance(parts, list):
        raise ProtocolError(INVALID_PARAMS, "Invalid Params: message.parts must be a list")
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            raise ProtocolError(
                CONTENT_TYPE_NOT_SUPPORTED, "ContentTypeNotSupported: unsupported message part"
            )
        kind = part.get("kind")
        if "text" in part and kind in (None, "text"):
            chunks.append(str(part.get("text") or ""))
            continue
        if "data" in part and kind in (None, "data"):
            rendered = json.dumps(part.get("data"), ensure_ascii=False, sort_keys=True)
            chunks.append(f"```json\n{rendered}\n```")
            continue
        raise ProtocolError(
            CONTENT_TYPE_NOT_SUPPORTED,
            "ContentTypeNotSupported: only text and data parts are accepted",
        )
    return "\n\n".join(chunks)


# ── state mapping ────────────────────────────────────────────────────────────


def _parse_iso_unix(text: Any) -> float | None:
    """An ISO-8601 timestamp as unix seconds, or ``None`` if unparseable."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def newest_answer_at(entry: dict | None) -> str | None:
    """The newest ``answer_events[-1].at`` ISO timestamp on a task entry.

    A continuation records one ``{"at", "questions"}`` event per answered
    round; only the timestamp matters for the race mapping below. Missing or
    malformed entries are simply "no continuation", never an error.
    """
    if not isinstance(entry, dict):
        return None
    events = entry.get("answer_events")
    if not isinstance(events, list):
        return None
    for event in reversed(events):
        if isinstance(event, dict) and event.get("at"):
            return event["at"]
    return None


def _resumed_after_failure(row: dict, answer_at: str | None) -> bool:
    """Whether a continued task has outrun its still-stale failed row.

    A continuation appends an ``answer_event`` and flips the profile to
    ``ready`` before the re-spawned run updates ``task_runs``. Until that write
    the row still says ``failed``/``rolled_back``; the state must read
    ``working`` so GetTask, the SSE stream and push all agree.
    """
    if not answer_at:
        return False
    answer_unix = _parse_iso_unix(answer_at)
    if answer_unix is None:
        return False
    updated_at = row.get("updated_at")
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        return False
    return answer_unix > float(updated_at)


def task_state(
    row: dict | None,
    profile: dict | None,
    cancel_requested: bool,
    answer_at: str | None = None,
) -> str:
    """Map a run row + profile + cancel flag to a v1.0 task state.

    ``row`` is what ``_run_row`` returns (or ``None`` before the run's first DB
    write). The ordering is the contract's: a live status wins over everything;
    a ``needs_answers`` failure is ``input_required`` (not ``failed``) so the
    caller is invited to answer; ``cancel_requested`` turns a later failure into
    ``canceled``; ``not_needed``/``superseded`` are cancellations, not defects.

    ``answer_at`` is the newest continuation timestamp from the task entry. A
    failed/rolled_back row whose ``updated_at`` predates it, with the profile no
    longer ``needs_answers``, is the resumed run not having written its row yet
    — it reads ``working``, not ``failed``.
    """
    if not row:
        return TASK_STATE_SUBMITTED
    status = row.get("status")
    if status in run_status.LIVE:
        return TASK_STATE_WORKING
    if status == "published":
        return TASK_STATE_COMPLETED
    if status in ("failed", "rolled_back"):
        if isinstance(profile, dict) and profile.get("profile_status") == "needs_answers":
            return TASK_STATE_INPUT_REQUIRED
        if cancel_requested:
            return TASK_STATE_CANCELED
        if _resumed_after_failure(row, answer_at):
            return TASK_STATE_WORKING
        return TASK_STATE_FAILED
    if status in ("not_needed", "superseded"):
        return TASK_STATE_CANCELED
    # An unknown terminal-ish status is a failure, never a silent success.
    return TASK_STATE_FAILED


def is_terminal_state(state: str) -> bool:
    """Whether a v1.0 task state can no longer be canceled."""
    return state in _TERMINAL_TASK_STATES


def state_for_version(state: str, version: str) -> str:
    """Render a v1.0 state in the dialect the request used."""
    if version == "1.0":
        return state
    return _V03_STATE.get(state, state)


# ── profile questions ────────────────────────────────────────────────────────


def _questions(profile: dict | None) -> list[str]:
    """The planner's questions, accepting the store's two field spellings."""
    if not isinstance(profile, dict):
        return []
    raw = profile.get("profile_questions") or profile.get("human_questions") or []
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]


def _status_message(questions: list[str], version: str) -> dict:
    text = "\n".join(questions)
    if version == "1.0":
        return {
            "role": "ROLE_AGENT",
            "messageId": "status",
            "parts": [{"text": text}],
        }
    return {
        "kind": "message",
        "role": "agent",
        "messageId": "status",
        "parts": [{"kind": "text", "text": text}],
    }


# ── artifacts ────────────────────────────────────────────────────────────────


def _run_summary_data(row: dict, recipe: str | None) -> dict:
    return {
        "run_id": row.get("id"),
        "recipe": recipe,
        "status": row.get("status"),
        "verdict": row.get("verdict"),
        "cost_usd": row.get("cost_usd"),
        "duration_ms": row.get("duration_ms"),
        "artifact_hash": row.get("artifact_hash"),
    }


def _one_line_summary(row: dict, recipe: str | None, run_id: str) -> str:
    return (
        f"run {run_id} ({recipe or 'unknown recipe'}): "
        f"{row.get('status')} · verdict {row.get('verdict')} · "
        f"{row.get('duration_ms')} ms · ${row.get('cost_usd')}"
    )


def build_run_summary(row: dict, recipe: str | None, run_id: str, version: str) -> dict:
    """The single artifact attached to a completed/failed task.

    The data part carries the run's outcome; the text part is a one-line
    summary. Neither carries a filesystem path — the caller gets the verdict,
    not the operator's directory layout.
    """
    data = _run_summary_data(row, recipe)
    text = _one_line_summary(row, recipe, run_id)
    if version == "1.0":
        parts = [
            {"data": data, "mediaType": "application/json"},
            {"text": text, "mediaType": "text/plain"},
        ]
    else:
        parts = [
            {"kind": "data", "data": data, "mediaType": "application/json"},
            {"kind": "text", "text": text, "mediaType": "text/plain"},
        ]
    return {"artifactId": "run-summary", "name": "run-summary", "parts": parts}


# ── task object ──────────────────────────────────────────────────────────────


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_status(
    state: str,
    profile: dict | None,
    version: str,
    *,
    timestamp: str | None = None,
) -> dict:
    """One A2A ``TaskStatus`` object in the requested dialect.

    ``state`` is always the v1.0 enum. ``input_required`` carries the planner's
    questions as an agent message. Shared by the task object and the streaming
    status-update events so both read identically.
    """
    status: dict[str, Any] = {
        "state": state_for_version(state, version),
        "timestamp": timestamp or now_iso(),
    }
    if state == TASK_STATE_INPUT_REQUIRED:
        questions = _questions(profile)
        if questions:
            status["message"] = _status_message(questions, version)
    return status


def build_task(
    *,
    run_id: str,
    context_id: str,
    state: str,
    row: dict | None,
    profile: dict | None,
    recipe: str | None,
    version: str,
) -> dict:
    """Shape one A2A ``Task`` in the requested dialect.

    ``state`` is always the v1.0 enum; this function translates it for v0.3.
    ``input_required`` carries the planner's questions as an agent message, and
    ``completed``/``failed`` carry the run-summary artifact.
    """
    status = build_status(state, profile, version)

    task: dict[str, Any] = {
        "id": run_id,
        "contextId": context_id,
        "status": status,
    }
    if state in (TASK_STATE_COMPLETED, TASK_STATE_FAILED) and row is not None:
        task["artifacts"] = [build_run_summary(row, recipe, run_id, version)]
    if version != "1.0":
        task["kind"] = "task"
    return task


# ── streaming event payloads ─────────────────────────────────────────────────


def build_status_update(
    *,
    task_id: str,
    context_id: str,
    state: str,
    profile: dict | None,
    version: str,
    final: bool,
) -> dict:
    """A status-change event result.

    v1.0 wraps the update in ``{"statusUpdate": {taskId, contextId, status}}``;
    v0.3 carries the fields flat with ``kind: "status-update"`` and a ``final``
    flag that is true only when this update ends the stream.
    """
    status = build_status(state, profile, version)
    if version == "1.0":
        return {
            "statusUpdate": {
                "taskId": task_id,
                "contextId": context_id,
                "status": status,
            }
        }
    return {
        "kind": "status-update",
        "taskId": task_id,
        "contextId": context_id,
        "status": status,
        "final": bool(final),
    }


def build_artifact_update(
    *,
    task_id: str,
    context_id: str,
    row: dict,
    recipe: str | None,
    run_id: str,
    version: str,
) -> dict:
    """An artifact event carrying the run-summary.

    v1.0 uses ``{"artifactUpdate": {taskId, contextId, artifact, index: 0}}``;
    v0.3 uses ``kind: "artifact-update"`` with ``lastChunk: true`` because a
    run-summary artifact is emitted whole in one chunk.
    """
    artifact = build_run_summary(row, recipe, run_id, version)
    if version == "1.0":
        return {
            "artifactUpdate": {
                "taskId": task_id,
                "contextId": context_id,
                "artifact": artifact,
                "index": 0,
            }
        }
    return {
        "kind": "artifact-update",
        "taskId": task_id,
        "contextId": context_id,
        "artifact": artifact,
        "lastChunk": True,
    }
