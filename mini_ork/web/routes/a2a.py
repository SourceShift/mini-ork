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
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from mini_ork import apikeys
from mini_ork.a2a import card as card_mod
from mini_ork.a2a import config as config_mod
from mini_ork.a2a import protocol, push, store

from .. import deps

logger = logging.getLogger(__name__)

router = APIRouter(tags=["a2a"])

#: Time seams. ``_stream_task`` reads the clock and pauses only through these
#: names, so tests monkeypatch them for an instant virtual clock and the
#: generator never sleeps for real.
_sleep = time.sleep
_monotonic = time.monotonic

#: An SSE comment line keeps proxies from cutting an idle stream.
_KEEPALIVE_SECONDS = 15.0

_V1_METHODS = {
    "SendMessage": ("send", "1.0"),
    "SendStreamingMessage": ("send_stream", "1.0"),
    "GetTask": ("get", "1.0"),
    "SubscribeToTask": ("subscribe", "1.0"),
    "CancelTask": ("cancel", "1.0"),
    "CreateTaskPushNotificationConfig": ("push_set", "1.0"),
    "GetTaskPushNotificationConfig": ("push_get", "1.0"),
    "ListTaskPushNotificationConfigs": ("push_list", "1.0"),
    "DeleteTaskPushNotificationConfig": ("push_delete", "1.0"),
}
_V03_METHODS = {
    "message/send": ("send", "0.3"),
    "message/stream": ("send_stream", "0.3"),
    "tasks/get": ("get", "0.3"),
    "tasks/resubscribe": ("subscribe", "0.3"),
    "tasks/cancel": ("cancel", "0.3"),
    "tasks/pushNotificationConfig/set": ("push_set", "0.3"),
    "tasks/pushNotificationConfig/get": ("push_get", "0.3"),
    "tasks/pushNotificationConfig/list": ("push_list", "0.3"),
    "tasks/pushNotificationConfig/delete": ("push_delete", "0.3"),
}
_ACCEPTED_VERSIONS = frozenset({"1.0", "0.3"})

#: A task may hold this many webhook configs; a further one is -32602.
_MAX_PUSH_CONFIGS = 5
#: A webhook token, when given, is at most this many printable ASCII chars.
_MAX_PUSH_TOKEN = 256

#: States after which the event generator stops: a terminal state, plus
#: ``input_required`` where the caller must answer on a new request.
_STREAM_STOP_STATES = frozenset(
    {
        protocol.TASK_STATE_COMPLETED,
        protocol.TASK_STATE_FAILED,
        protocol.TASK_STATE_CANCELED,
        protocol.TASK_STATE_REJECTED,
        protocol.TASK_STATE_INPUT_REQUIRED,
    }
)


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
            "SELECT id, status, verdict, cost_usd, duration_ms, artifact_hash, "
            "updated_at FROM task_runs WHERE id = ?",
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
    """Re-enter the run's lifecycle so the planner re-plans with the answers.

    A retry would replay the existing ``plan.json``; a profile-gated run wrote
    a hollow one (``needs_answers``, empty decomposition), so its saved
    answers would be dropped. ``resume --reenter`` re-runs classify → profile →
    plan → execute for the same run id, and the planner sees the answers. The
    child is detached through :func:`mini_ork.web.control.spawn_detached`, so
    the route never blocks on a run.
    """
    import sys

    from .. import control

    root = control._mini_ork_root()
    inbox = Path(home) / "runs-inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    log_path = inbox / f"{run_id}.continue-{int(time.time())}.log"
    return control.spawn_detached(
        [sys.executable, str(root / "bin" / "mini-ork"), "resume", run_id,
         "--reenter"],
        Path(home),
        log_path,
    )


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


def _task_state(entry: dict, row: dict | None, profile: dict | None) -> str:
    """The one state computation shared by GetTask, the SSE stream and later
    push: the row + profile + cancel flag, plus the post-continuation race (a
    newer answer event than the stale row's ``updated_at`` reads ``working``)."""
    return protocol.task_state(
        row,
        profile,
        bool(entry.get("cancel_requested")),
        protocol.newest_answer_at(entry),
    )


def _done(run_id: str, entry: dict, row: dict | None, home: Path, version: str) -> dict:
    profile = _read_profile(home, run_id)
    state = _task_state(entry, row, profile)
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
    state = _task_state(entry, row, profile)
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


@dataclass
class _SendStart:
    """The result of the shared send path: the launched or resumed task and the
    store entry both the HTTP and the streaming response build on."""

    run_id: str
    entry: dict
    result: dict


def _prepare_send(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
    version: str,
) -> _SendStart:
    """Validate, authorize, launch (or resume) and record one SendMessage.

    ``SendMessage`` and ``SendStreamingMessage`` share this path so validation,
    scope and store behaviour cannot drift between them. Every failure here
    happens *before* any stream exists, so the route answers it as a plain
    JSON-RPC error.
    """
    message = params.get("message")
    if not isinstance(message, dict):
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: message is required"
        )
    if message.get("taskId"):
        task = _continue_task(home, check, params, message, version)
        run_id = str(message.get("taskId"))
        entry = store.get_entry(home, run_id) or {}
        result = {"task": task} if version == "1.0" else task
        return _SendStart(run_id=run_id, entry=entry, result=result)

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

    # Validate an inline webhook before launching, so a bad URL cannot leave a
    # started run behind.
    inline_config = _inline_push_config(params, cfg)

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
    entry = {
        "key_id": check.key_id,
        "context_id": context_id,
        "skill": skill,
        "created_at": protocol.now_iso(),
        "cancel_requested": False,
        "a2a_version": version,
    }
    if inline_config is not None:
        entry["push_configs"] = [inline_config]
    store.put_entry(home, run_id, entry)
    if inline_config is not None:
        push.ensure_notifier(home)

    task = protocol.build_task(
        run_id=run_id,
        context_id=context_id,
        state=protocol.TASK_STATE_SUBMITTED,
        row=None,
        profile=None,
        recipe=skill,
        version=version,
    )
    result = {"task": task} if version == "1.0" else task
    return _SendStart(run_id=run_id, entry=entry, result=result)


def _handle_send(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
    version: str,
) -> dict:
    return _prepare_send(home, cfg, check, params, version).result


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
    state = _task_state(entry, row, profile)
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
        state=protocol.task_state(
            row, profile, True, protocol.newest_answer_at(entry)
        ),
        row=row,
        profile=profile,
        recipe=entry.get("skill"),
        version=version,
    )
    return task


# ── Push notifications ───────────────────────────────────────────────────────


def _push_configs(entry: dict) -> list:
    configs = entry.get("push_configs")
    return configs if isinstance(configs, list) else []


def _push_task_id(params: dict) -> str:
    task_id = params.get("taskId")
    if not isinstance(task_id, str) or not task_id.strip():
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: taskId is required"
        )
    return task_id.strip()


def _push_config_id(params: dict) -> str:
    config_id = params.get("id")
    if not isinstance(config_id, str) or not config_id.strip():
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, "Invalid Params: id is required"
        )
    return config_id.strip()


def _valid_push_token(token: object) -> bool:
    if not isinstance(token, str) or len(token) > _MAX_PUSH_TOKEN:
        return False
    return all(0x20 <= ord(char) <= 0x7E for char in token)


def _parse_push_config(raw: object, cfg: config_mod.A2AConfig) -> dict:
    """Validate one incoming config into its stored form (``id``, ``url``,
    optional ``token``) or raise -32602. The token is validated, never echoed."""
    if not isinstance(raw, dict):
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS,
            "Invalid Params: pushNotificationConfig is required",
        )
    url = raw.get("url")
    if not isinstance(url, str) or not url.strip():
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS,
            "Invalid Params: pushNotificationConfig.url is required",
        )
    url = url.strip()
    config: dict[str, Any] = {"url": url}

    raw_id = raw.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        config["id"] = raw_id.strip()
    else:
        config["id"] = uuid.uuid4().hex

    if raw.get("token") is not None:
        token = raw.get("token")
        if not _valid_push_token(token):
            raise protocol.ProtocolError(
                protocol.INVALID_PARAMS,
                "Invalid Params: pushNotificationConfig.token must be at most "
                f"{_MAX_PUSH_TOKEN} printable ASCII characters",
            )
        config["token"] = token

    try:
        push.check_push_url(url, cfg)
    except push.PushUrlError as exc:
        raise protocol.ProtocolError(
            protocol.INVALID_PARAMS, f"Invalid Params: {exc}"
        ) from None
    return config


def _public_push_config(config: dict) -> dict:
    """A stored config without its token — the only shape a route returns."""
    return {"id": config.get("id"), "url": config.get("url")}


def _inline_push_config(
    params: dict, cfg: config_mod.A2AConfig
) -> dict | None:
    """The ``configuration.pushNotificationConfig`` on a send, validated."""
    configuration = params.get("configuration")
    if not isinstance(configuration, dict):
        return None
    raw = configuration.get("pushNotificationConfig")
    if raw is None:
        return None
    return _parse_push_config(raw, cfg)


def _handle_push_set(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
) -> dict:
    task_id = _push_task_id(params)
    entry = _owned_entry(home, check, task_id)
    state = _task_state(entry, _run_row(home, task_id), _read_profile(home, task_id))
    if protocol.is_terminal_state(state):
        raise protocol.ProtocolError(
            protocol.UNSUPPORTED_OPERATION,
            f"UnsupportedOperation: task {task_id} has already finished",
        )

    raw = params.get("pushNotificationConfig")
    if not isinstance(raw, dict):
        raw = params.get("config")
    config = _parse_push_config(raw, cfg)

    def mutate(current: dict) -> bool:
        configs = list(_push_configs(current))
        if len(configs) >= _MAX_PUSH_CONFIGS:
            raise protocol.ProtocolError(
                protocol.INVALID_PARAMS,
                f"Invalid Params: at most {_MAX_PUSH_CONFIGS} push notification "
                "configs are allowed per task",
            )
        configs.append(config)
        current["push_configs"] = configs
        return True

    store.mutate_entry(home, task_id, mutate)
    push.ensure_notifier(home)
    return {"taskId": task_id, "pushNotificationConfig": _public_push_config(config)}


def _handle_push_get(
    home: Path, check: apikeys.KeyCheck, params: dict
) -> dict:
    task_id = _push_task_id(params)
    config_id = _push_config_id(params)
    entry = _owned_entry(home, check, task_id)
    for config in _push_configs(entry):
        if isinstance(config, dict) and config.get("id") == config_id:
            return {
                "taskId": task_id,
                "pushNotificationConfig": _public_push_config(config),
            }
    raise protocol.ProtocolError(
        protocol.INVALID_PARAMS,
        f"Invalid Params: no push notification config {config_id!r}",
    )


def _handle_push_list(
    home: Path, check: apikeys.KeyCheck, params: dict
) -> dict:
    task_id = _push_task_id(params)
    entry = _owned_entry(home, check, task_id)
    return {
        "taskId": task_id,
        "pushNotificationConfigs": [
            _public_push_config(config)
            for config in _push_configs(entry)
            if isinstance(config, dict)
        ],
    }


def _handle_push_delete(
    home: Path, check: apikeys.KeyCheck, params: dict
) -> dict:
    task_id = _push_task_id(params)
    config_id = _push_config_id(params)
    _owned_entry(home, check, task_id)

    def mutate(current: dict) -> bool:
        current["push_configs"] = [
            config
            for config in _push_configs(current)
            if not (isinstance(config, dict) and config.get("id") == config_id)
        ]
        return True

    store.mutate_entry(home, task_id, mutate)
    return {}


# ── Server-Sent Events streaming ─────────────────────────────────────────────


def _sse_frame(payload: dict) -> str:
    """One SSE data frame: a single JSON-RPC envelope on one ``data:`` line."""
    return f"data: {json.dumps(payload)}\n\n"


def _task_result(task: dict, version: str) -> dict:
    """The first streaming event's result: ``{"task": ...}`` for v1.0, the Task
    itself (with ``kind: "task"``) for v0.3 — matching the non-streaming send."""
    return {"task": task} if version == "1.0" else task


def _status_signature(state: str, profile: dict | None, version: str) -> tuple:
    """What a status change is detected on: the state and the status message.

    The status timestamp is deliberately excluded — it changes on every poll
    and must not turn an unchanged state into a duplicate event.
    """
    message = protocol.build_status(state, profile, version).get("message")
    return (state, json.dumps(message, sort_keys=True) if message else None)


def _stream_response(events: Iterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _stream_task(
    home: Path,
    run_id: str,
    entry: dict,
    version: str,
    request_id: Any,
    cfg: config_mod.A2AConfig,
) -> Iterator[str]:
    """Yield one SSE frame per A2A event for ``run_id`` until it stops.

    The first event is the task's current state. Each poll re-reads the row,
    the profile and the store entry through the seams, so no store lock and no
    DB connection is held across a pause. A terminal task (a resubscribe to a
    finished run) yields one -32004 error event and closes. ``_monotonic`` and
    ``_sleep`` are module seams, so tests drive an instant virtual clock.
    """
    poll_seconds = max(1, int(cfg.stream_poll_seconds))
    max_seconds = int(cfg.max_stream_seconds)
    recipe = entry.get("skill")
    context_id = str(entry.get("context_id") or run_id)

    row = _run_row(home, run_id)
    profile = _read_profile(home, run_id)
    entry = store.get_entry(home, run_id) or entry
    state = _task_state(entry, row, profile)

    if protocol.is_terminal_state(state):
        yield _sse_frame(
            protocol.error_envelope(
                request_id,
                protocol.UNSUPPORTED_OPERATION,
                f"UnsupportedOperation: task {run_id} has already finished",
            )
        )
        return

    task = protocol.build_task(
        run_id=run_id,
        context_id=context_id,
        state=state,
        row=row,
        profile=profile,
        recipe=recipe,
        version=version,
    )
    yield _sse_frame(
        protocol.result_envelope(request_id, _task_result(task, version))
    )

    last_output = _monotonic()
    started = last_output
    if state in _STREAM_STOP_STATES:
        # input-required at entry: the caller answers on a new request.
        return

    last_sig = _status_signature(state, profile, version)
    last_state = state
    last_profile = profile

    while True:
        _sleep(poll_seconds)
        now = _monotonic()
        if now - started >= max_seconds:
            # Cutoff: one last update of the current state, non-final, so the
            # caller can resubscribe and keep following the run.
            update = protocol.build_status_update(
                task_id=run_id,
                context_id=context_id,
                state=last_state,
                profile=last_profile,
                version=version,
                final=False,
            )
            yield _sse_frame(protocol.result_envelope(request_id, update))
            return
        if now - last_output >= _KEEPALIVE_SECONDS:
            yield ": keepalive\n\n"
            last_output = now

        row = _run_row(home, run_id)
        profile = _read_profile(home, run_id)
        entry = store.get_entry(home, run_id) or entry
        state = _task_state(entry, row, profile)
        sig = _status_signature(state, profile, version)
        if sig == last_sig:
            continue

        # The run-summary artifact precedes the final status on completion.
        if (
            state in (protocol.TASK_STATE_COMPLETED, protocol.TASK_STATE_FAILED)
            and row is not None
        ):
            artifact = protocol.build_artifact_update(
                task_id=run_id,
                context_id=context_id,
                row=row,
                recipe=recipe,
                run_id=run_id,
                version=version,
            )
            yield _sse_frame(protocol.result_envelope(request_id, artifact))

        final = state in _STREAM_STOP_STATES
        update = protocol.build_status_update(
            task_id=run_id,
            context_id=context_id,
            state=state,
            profile=profile,
            version=version,
            final=final,
        )
        yield _sse_frame(protocol.result_envelope(request_id, update))
        last_output = _monotonic()
        last_sig = sig
        last_state = state
        last_profile = profile
        if final:
            return


def _handle_send_streaming(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
    version: str,
    request_id: Any,
) -> StreamingResponse:
    """Start a task and stream its progress — the shared send path, then SSE."""
    start = _prepare_send(home, cfg, check, params, version)
    return _stream_response(
        _stream_task(home, start.run_id, start.entry, version, request_id, cfg)
    )


def _handle_subscribe(
    home: Path,
    cfg: config_mod.A2AConfig,
    check: apikeys.KeyCheck,
    params: dict,
    version: str,
    request_id: Any,
) -> StreamingResponse:
    """Re-attach to an existing task, ownership checked as GetTask does."""
    run_id = _run_id_from(params)
    entry = _owned_entry(home, check, run_id)
    return _stream_response(
        _stream_task(home, run_id, entry, version, request_id, cfg)
    )


@router.post("/a2a", response_model=None)
async def jsonrpc(request: Request) -> JSONResponse | StreamingResponse:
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
        if kind == "send_stream":
            return _handle_send_streaming(
                home, cfg, check, params, version, rpc_id
            )
        if kind == "subscribe":
            return _handle_subscribe(home, cfg, check, params, version, rpc_id)
        if kind == "send":
            result = _handle_send(home, cfg, check, params, version)
        elif kind == "get":
            result = _handle_get(home, check, params, version)
        elif kind == "push_set":
            result = _handle_push_set(home, cfg, check, params)
        elif kind == "push_get":
            result = _handle_push_get(home, check, params)
        elif kind == "push_list":
            result = _handle_push_list(home, check, params)
        elif kind == "push_delete":
            result = _handle_push_delete(home, check, params)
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
