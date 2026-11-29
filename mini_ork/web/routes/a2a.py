"""A2A HTTP surface: the Agent Card and the JSON-RPC endpoint.

Three routes:

* ``GET /.well-known/agent-card.json`` — the public Agent Card.
* ``GET /.well-known/agent.json``       — the pre-1.0 path, same body.
* ``POST /a2a``                         — JSON-RPC for SendMessage / GetTask /
  CancelTask and their v0.3 aliases.

Two rules govern the whole module:

1. **The home is never chosen by the caller.** Every route resolves it through
   :func:`mini_ork.web.deps.get_default_home`. The ``X-Mini-Ork-Home`` header
   and the ``?home=`` query are deliberately not read: a remote A2A caller
   must not be able to redirect reads or writes into another workspace.
2. **The bearer token is never echoed.** Auth failures say only "unauthorized";
   the token itself is never placed in a response or a log line.

The request seams — :func:`_launch`, :func:`_run_row`, :func:`_stop`,
:func:`_save_answers`, :func:`_resume` and :func:`_client_is_local` — are
module-level names so tests can monkeypatch them and exercise every path
without launching a run.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mini_ork import apikeys
from mini_ork.a2a import card as card_mod
from mini_ork.a2a import config as config_mod
from mini_ork.a2a import protocol, store

from .. import deps

logger = logging.getLogger(__name__)

router = APIRouter(tags=["a2a"])

_V1_METHODS = {
    "SendMessage": ("send", "1.0"),
    "GetTask": ("get", "1.0"),
    "CancelTask": ("cancel", "1.0"),
}
_V03_METHODS = {
    "message/send": ("send", "0.3"),
    "tasks/get": ("get", "0.3"),
    "tasks/cancel": ("cancel", "0.3"),
}
#: Methods that are real A2A operations mini-ork has not implemented. They are
#: answered -32004 rather than -32601 so a caller can tell "not supported" from
#: "you invented a method".
_UNSUPPORTED_METHODS = frozenset(
    {
        "SendStreamingMessage",
        "message/stream",
        "tasks/resubscribe",
        "tasks/pushNotificationConfig/set",
        "tasks/pushNotificationConfig/get",
        "tasks/pushNotificationConfig/list",
        "tasks/pushNotificationConfig/delete",
    }
)
_ACCEPTED_VERSIONS = frozenset({"1.0", "0.3"})


class _ScopeDenied(Exception):
    """The key is valid but not scoped for the skill it asked to run."""


# ── request seams (monkeypatched in tests) ───────────────────────────────────


def _launch(home: Path, recipe: str, kickoff: str) -> dict:
    from ..control import launch_run

    return launch_run(home, recipe, kickoff)


def _run_row(home: Path, run_id: str) -> dict | None:
    from ..db import db_for

    try:
        return db_for(Path(home)).row(
            "SELECT id, status, verdict, cost_usd, duration_ms, artifact_hash "
            "FROM task_runs WHERE id = ?",
            (run_id,),
        )
    except (FileNotFoundError, OSError, sqlite3.DatabaseError) as exc:
        # A run that has not written its first DB row yet (or a home without a
        # state.db) is "no row yet", which maps to SUBMITTED — not an error.
        logger.debug("a2a: no task_runs row for %s: %s", run_id, exc)
        return None


def _stop(home: Path, run_id: str) -> dict:
    from ..control import stop_run
    from ..db import db_for

    return stop_run(Path(home), db_for(Path(home)), run_id)


def _save_answers(home: Path, run_id: str, answers_by_text: dict[str, str]) -> dict:
    """Store answers on the run's profile — the *same* path the board uses.

    The map is keyed by question **text**: that is what the planner re-reads
    when it re-dispatches, so an id here would answer a question never asked.
    """
    from ..control import save_answers

    return save_answers(Path(home), run_id, answers_by_text)


def _resume(home: Path, run_id: str) -> dict:
    """Re-spawn a parked run — the *same* retry the board's ``retry`` verb uses."""
    from mini_ork.cli import board_cmd

    return board_cmd._act_retry(Path(home), run_id, ack_change=True)


def _client_is_local(request: Request) -> bool:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return host in ("127.0.0.1", "::1", "localhost")


# ── response helpers ─────────────────────────────────────────────────────────


def _error(status_code: int, message: str, *, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code, headers=headers)


def _unauthorized() -> JSONResponse:
    return _error(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})


def _resolve_config() -> tuple[config_mod.A2AConfig | None, JSONResponse | None]:
    """Load config + apply enablement. Returns ``(config, error_response)``."""
    home = deps.get_default_home()
    try:
        cfg = config_mod.load_config(home)
    except config_mod.A2AConfigError as exc:
        return None, _error(503, str(exc))
    if not cfg.enabled:
        return None, _error(404, "a2a not enabled")
    return cfg, None


def _authorize(home: Path, request: Request):
    """Verify the bearer key. Returns ``(check, error_response)``."""
    token = apikeys.bearer_token(request.headers.get("authorization"))
    if not token:
        return None, _unauthorized()
    try:
        check = apikeys.verify_key(home, token)
    except apikeys.ApiKeyConfigError as exc:
        return None, _error(503, str(exc))
    if not check.ok:
        return None, _unauthorized()
    return check, None


# ── Agent Card ───────────────────────────────────────────────────────────────


def _card_response(request: Request) -> JSONResponse:
    cfg, error = _resolve_config()
    if error is not None:
        return error
    assert cfg is not None
    if cfg.tier == "simple" and not _client_is_local(request):
        return _error(403, "a2a simple tier is limited to loopback callers")
    try:
        body = card_mod.build_agent_card(
            deps.get_default_home(), cfg, str(request.base_url)
        )
    except config_mod.A2AConfigError as exc:
        return _error(503, str(exc))
    return JSONResponse(body)


@router.get("/.well-known/agent-card.json")
def agent_card(request: Request) -> JSONResponse:
    return _card_response(request)


@router.get("/.well-known/agent.json")
def legacy_agent_card(request: Request) -> JSONResponse:
    return _card_response(request)


# ── JSON-RPC ─────────────────────────────────────────────────────────────────


def _pick_skill(params: dict, message: dict, cfg: config_mod.A2AConfig) -> str:
    """Resolve which configured skill to run, or raise -32602."""
    skill = _metadata_skill(params.get("metadata")) or _metadata_skill(
        message.get("metadata")
    )
    if skill is None:
        if len(cfg.skills) == 1:
            skill = cfg.skills[0]
        else:
            raise protocol.ProtocolError(
                protocol.INVALID_PARAMS,
                "Invalid Params: metadata.skill is required when multiple skills "
                "are configured",
            )
    if skill not in cfg.skills:
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS,
            f"Invalid Params: skill {skill!r} is not exposed by this agent",
        )
    return skill


def _metadata_skill(metadata: Any) -> str | None:
    if not isinstance(metadata, dict):
        return None
    skill = metadata.get("skill")
    if isinstance(skill, str) and skill.strip():
        return skill.strip()
    return None


def _check_scope(check: apikeys.KeyCheck, skill: str) -> None:
    scopes = check.scopes or ()
    if "*" in scopes or f"recipe:{skill}" in scopes:
        return
    raise _ScopeDenied()


def _read_profile(home: Path, run_id: str) -> dict:
    path = Path(home) / "runs" / run_id / "run_profile.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _owned_entry(home: Path, check: apikeys.KeyCheck, run_id: str) -> dict:
    """The task entry, or -32001 — the same answer for missing and foreign ids."""
    entry = store.get_entry(home, run_id)
    if entry is None or entry.get("key_id") != check.key_id:
        raise protocol.ProtocolError(protocol.TASK_NOT_FOUND, "TaskNotFound: no such task")
    return entry


def _done(run_id: str, entry: dict, row: dict | None, home: Path, version: str) -> dict:
    cancel_requested = bool(entry.get("cancel_requested"))
    profile = _read_profile(home, run_id)
    state = protocol.task_state(row, profile, cancel_requested)
    return protocol.build_task(
        run_id=run_id,
        context_id=str(entry.get("context_id") or run_id),
        state=state,
        row=row,
        profile=profile,
        recipe=entry.get("skill"),
        version=version,
    )


def _invalid_params(message: str, pending: list[tuple[str, str]] | None = None):
    """An -32602 carrying the pending ``{id, text}`` pairs in its ``data``."""
    exc = protocol.ProtocolError(protocol.INVALID_PARAMS, message)
    if pending is not None:
        exc.data = {
            "questions": [{"id": qid, "text": text} for qid, text in pending]
        }
    return exc


def _metadata_answers(metadata: Any) -> dict | None:
    """The ``answers`` object on a metadata block, if it is a non-empty dict."""
    if not isinstance(metadata, dict):
        return None
    answers = metadata.get("answers")
    if isinstance(answers, dict) and answers:
        return answers
    return None


def _pending_questions(home: Path, run_id: str) -> list[tuple[str, str]]:
    """The profile's unanswered questions as ``(q<N>, text)`` — exactly what
    ``board_cmd._act_answer`` computes, so the two answer paths agree."""
    from mini_ork.cli.plan import _question_text
    from mini_ork.web.control import get_profile

    profile = get_profile(home, run_id)
    raw = profile.get("questions")
    questions = [_question_text(q) for q in raw] if isinstance(raw, list) else []
    answers = profile.get("answers")
    answered = set(answers.keys()) if isinstance(answers, dict) else set()
    return [
        (f"q{index}", text)
        for index, text in enumerate(questions, 1)
        if text not in answered
    ]


def _continue_task(
    home: Path,
    check: apikeys.KeyCheck,
    params: dict,
    message: dict,
    version: str,
) -> dict:
    """Answer the pending questions on an ``input_required`` task and resume it.

    Saves through :func:`_save_answers` and resumes through :func:`_resume` — the
    same save-and-retry path the board uses. Answer *text* is never logged and
    never stored on the task entry; only the answered question ids are recorded.
    """
    run_id = message.get("taskId")
    entry = _owned_entry(home, check, run_id)

    row = _run_row(home, run_id)
    profile = _read_profile(home, run_id)
    state = protocol.task_state(row, profile, bool(entry.get("cancel_requested")))
    if state != protocol.TASK_STATE_INPUT_REQUIRED:
        raise protocol.ProtocolError(
            protocol.UNSUPPORTED_OPERATION,
            f"task {run_id} is not waiting for input (state {state})",
        )

    pending = _pending_questions(home, run_id)
    answers_map = _metadata_answers(message.get("metadata")) or _metadata_answers(
        params.get("metadata")
    )

    answers_by_text: dict[str, str] = {}
    answered_ids: list[str] = []
    if answers_map is not None:
        by_id = {qid: text for qid, text in pending}
        by_text = {text: qid for qid, text in pending}
        resolved: dict[str, str] = {}
        for key, value in answers_map.items():
            if key in by_id:
                qid = key
            elif key in by_text:
                qid = by_text[key]
            else:
                raise _invalid_params(
                    f"Invalid Params: {key!r} is not a pending question", pending
                )
            if not isinstance(value, str) or not value.strip():
                raise _invalid_params(
                    f"Invalid Params: the answer for {qid} is empty", pending
                )
            resolved[qid] = value.strip()
        for qid, text in pending:
            if qid in resolved:
                answers_by_text[text] = resolved[qid]
                answered_ids.append(qid)
    else:
        joined = protocol.join_parts(message.get("parts"))
        if not pending:
            raise _invalid_params(
                f"Invalid Params: task {run_id} has no pending questions", pending
            )
        if len(pending) > 1:
            raise _invalid_params(
                "Invalid Params: several questions are pending; pass "
                "metadata.answers",
                pending,
            )
        answer = joined.strip()
        if not answer:
            raise _invalid_params("Invalid Params: the answer is empty", pending)
        qid, text = pending[0]
        answers_by_text[text] = answer
        answered_ids.append(qid)

    try:
        saved = _save_answers(home, run_id, answers_by_text)
    except protocol.ProtocolError:
        raise
    except Exception as exc:  # noqa: BLE001 — surface any save fault as -32603
        logger.debug("a2a: save_answers raised: %s", exc)
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, f"save answers failed: {exc}"
        ) from None
    if isinstance(saved, dict) and saved.get("ok") is False:
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, str(saved.get("error") or "save answers failed")
        )

    try:
        resumed = _resume(home, run_id)
    except Exception as exc:  # noqa: BLE001 — surface any resume fault as -32603
        logger.debug("a2a: resume raised: %s", exc)
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, f"resume failed: {exc}"
        ) from None
    if not isinstance(resumed, dict) or not resumed.get("ok"):
        detail = resumed.get("error") if isinstance(resumed, dict) else None
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, str(detail or "resume failed")
        )

    store.append_answer_event(
        home, run_id, {"at": protocol.now_iso(), "questions": answered_ids}
    )

    return protocol.build_task(
        run_id=run_id,
        context_id=str(entry.get("context_id") or run_id),
        state=protocol.TASK_STATE_WORKING,
        row=row,
        profile=profile,
        recipe=entry.get("skill"),
        version=version,
    )


def _handle_send(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
    version: str,
) -> dict:
    message = params.get("message")
    if not isinstance(message, dict):
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: message is required"
        )
    if message.get("taskId"):
        task = _continue_task(home, check, params, message, version)
        return {"task": task} if version == "1.0" else task

    skill = _pick_skill(params, message, cfg)
    _check_scope(check, skill)

    kickoff = protocol.join_parts(message.get("parts"))
    if not kickoff.strip():
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: the message has no text"
        )
    if len(kickoff.encode("utf-8")) > cfg.max_kickoff_bytes:
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS,
            f"Invalid Params: kickoff exceeds {cfg.max_kickoff_bytes} bytes",
        )

    try:
        launched = _launch(home, skill, kickoff)
    except Exception as exc:  # noqa: BLE001 — surface any launch fault as -32603
        logger.debug("a2a: launch raised: %s", exc)
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, f"launch failed: {exc}"
        ) from None
    if not isinstance(launched, dict) or not launched.get("ok"):
        detail = launched.get("error") if isinstance(launched, dict) else None
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, str(detail or "launch failed")
        )
    run_id = launched.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, "launch did not return a run id"
        )

    raw_context = message.get("contextId")
    context_id = raw_context if isinstance(raw_context, str) and raw_context else run_id
    store.put_entry(
        home,
        run_id,
        {
            "key_id": check.key_id,
            "context_id": context_id,
            "skill": skill,
            "created_at": protocol.now_iso(),
            "cancel_requested": False,
        },
    )

    task = protocol.build_task(
        run_id=run_id,
        context_id=context_id,
        state=protocol.TASK_STATE_SUBMITTED,
        row=None,
        profile=None,
        recipe=skill,
        version=version,
    )
    return {"task": task} if version == "1.0" else task


def _run_id_from(params: dict) -> str:
    run_id = params.get("id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: id is required"
        )
    return run_id.strip()


def _handle_get(
    home: Path, check: apikeys.KeyCheck, params: dict, version: str
) -> dict:
    run_id = _run_id_from(params)
    entry = _owned_entry(home, check, run_id)
    return _done(run_id, entry, _run_row(home, run_id), home, version)


def _handle_cancel(
    home: Path, check: apikeys.KeyCheck, params: dict, version: str
) -> dict:
    run_id = _run_id_from(params)
    entry = _owned_entry(home, check, run_id)
    row = _run_row(home, run_id)
    profile = _read_profile(home, run_id)
    state = protocol.task_state(row, profile, bool(entry.get("cancel_requested")))
    if protocol.is_terminal_state(state):
        raise protocol.ProtocolError(
            protocol.TASK_NOT_CANCELABLE,
            "TaskNotCancelable: the run has already finished",
        )

    try:
        stopped = _stop(home, run_id)
    except Exception as exc:  # noqa: BLE001 — surface any stop fault as -32603
        logger.debug("a2a: stop raised: %s", exc)
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, f"stop failed: {exc}"
        ) from None
    if not isinstance(stopped, dict) or not stopped.get("ok"):
        detail = stopped.get("error") if isinstance(stopped, dict) else None
        raise protocol.ProtocolError(
            protocol.INTERNAL_ERROR, str(detail or "stop failed")
        )

    store.set_cancel_requested(home, run_id)
    # The row is still live, so the task stays WORKING; a later failed row then
    # maps to CANCELED because cancel_requested is now set.
    task = protocol.build_task(
        run_id=run_id,
        context_id=str(entry.get("context_id") or run_id),
        state=protocol.task_state(row, profile, True),
        row=row,
        profile=profile,
        recipe=entry.get("skill"),
        version=version,
    )
    return task


@router.post("/a2a")
async def jsonrpc(request: Request) -> JSONResponse:
    cfg, error = _resolve_config()
    if error is not None:
        return error
    assert cfg is not None
    if cfg.tier == "simple" and not _client_is_local(request):
        return _error(403, "a2a simple tier is limited to loopback callers")

    home = deps.get_default_home()
    check, error = _authorize(home, request)
    if error is not None:
        return error
    assert check is not None

    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(
            protocol.error_envelope(None, protocol.PARSE_ERROR, "Parse error")
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            protocol.error_envelope(
                None, protocol.INVALID_REQUEST, "Invalid Request"
            )
        )

    rpc_id = payload.get("id")
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return JSONResponse(
            protocol.error_envelope(
                rpc_id, protocol.INVALID_REQUEST, "Invalid Request: method required"
            )
        )

    version_header = request.headers.get("a2a-version")
    if version_header is not None and version_header.strip() not in _ACCEPTED_VERSIONS:
        return JSONResponse(
            protocol.error_envelope(
                rpc_id,
                protocol.VERSION_NOT_SUPPORTED,
                f"VersionNotSupported: A2A-Version {version_header!r} is not supported",
            )
        )

    if method in _UNSUPPORTED_METHODS:
        return JSONResponse(
            protocol.error_envelope(
                rpc_id,
                protocol.UNSUPPORTED_OPERATION,
                f"UnsupportedOperation: {method} is not supported",
            )
        )
    route = _V1_METHODS.get(method) or _V03_METHODS.get(method)
    if route is None:
        return JSONResponse(
            protocol.error_envelope(
                rpc_id, protocol.METHOD_NOT_FOUND, f"Method not found: {method}"
            )
        )
    kind, version = route

    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return JSONResponse(
            protocol.error_envelope(
                rpc_id, protocol.INVALID_PARAMS, "Invalid Params: params must be an object"
            )
        )

    try:
        if kind == "send":
            result = _handle_send(home, cfg, check, params, version)
        elif kind == "get":
            result = _handle_get(home, check, params, version)
        else:
            result = _handle_cancel(home, check, params, version)
    except protocol.ProtocolError as exc:
        envelope = protocol.error_envelope(rpc_id, exc.code, exc.message)
        data = getattr(exc, "data", None)
        if data is not None:
            envelope["error"]["data"] = data
        return JSONResponse(envelope)
    except _ScopeDenied:
        return _error(403, "the API key is not scoped for this recipe")

    return JSONResponse(protocol.result_envelope(rpc_id, result))
