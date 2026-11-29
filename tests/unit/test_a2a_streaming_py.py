"""A2A SSE streaming: SendStreamingMessage / SubscribeToTask over ``/a2a``.

Every test is hermetic: a temporary mini-ork home per test, a minted API key,
and the request seams (``_launch``, ``_run_row``, ``_read_profile``,
``_client_is_local``) monkeypatched so no run is ever launched. The clock is a
virtual one: ``time.sleep`` / ``time.monotonic`` / ``time.time`` /
``asyncio.sleep`` and the routes module's ``_sleep`` / ``_monotonic`` seams are
all redirected, so no test ever sleeps in real time.

The test names carry the markers the kickoff's Done-When checks select on:
``send``, ``v03``, ``input_required``, ``dedupe``, ``subscribe``,
``max_stream``, ``errors``, ``card``/``race`` and ``config``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from starlette.testclient import TestClient

import mini_ork
from mini_ork import apikeys
from mini_ork.a2a import config as config_mod
from mini_ork.a2a import protocol as protocol_mod
from mini_ork.a2a import store
from mini_ork.web import deps
from mini_ork.web.routes import a2a as a2a_routes

SKILL = "code-fix"
RPC_ID = "req-1"
QUESTION = "Which repository should the fix target?"

_T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _unix(seconds: int) -> float:
    return (_T0 + timedelta(seconds=seconds)).timestamp()


def _iso(seconds: int) -> str:
    return (_T0 + timedelta(seconds=seconds)).isoformat()


def _row(status: str, updated_sec: int, *, run_id: str = "run-1", verdict=None) -> dict:
    return {
        "id": run_id,
        "status": status,
        "verdict": verdict,
        "cost_usd": 0.25,
        "duration_ms": 1234,
        "artifact_hash": "abc123",
        "updated_at": _unix(updated_sec),
    }


# ── virtual clock ────────────────────────────────────────────────────────────


class VirtualClock:
    """Sleep advances virtual time; monotonic reads it. Never sleeps for real."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds) -> None:
        self.now += float(seconds)
        self.sleeps.append(float(seconds))

    async def asleep(self, seconds) -> None:
        self.sleep(seconds)

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now + 1_700_000_000


def _install_virtual_clock(monkeypatch, clock: VirtualClock) -> None:
    """Intercept every plausible time path: the stdlib functions globally and
    any module-level sleep/monotonic/clock seam the routes module defines.

    Matching is by name and callability, not by type: a seam written as
    ``_sleep = time.sleep`` is a builtin method, not a Python function.
    """
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "time", clock.wall)
    monkeypatch.setattr(asyncio, "sleep", clock.asleep)
    for name in list(vars(a2a_routes)):
        if name.startswith("__"):
            continue
        if not callable(getattr(a2a_routes, name, None)):
            continue
        lower = name.lower()
        if "sleep" in lower:
            monkeypatch.setattr(a2a_routes, name, clock.sleep)
        elif "monotonic" in lower or "clock" in lower:
            monkeypatch.setattr(a2a_routes, name, clock.monotonic)


# ── row scripting ────────────────────────────────────────────────────────────


class RowScript:
    """A faked ``_run_row`` serving scripted rows in order, then repeating the
    last one. ``terminal_after`` bounds a misbehaving generator: past it the
    script synthesises a ``published`` row so the suite fails rather than hangs.
    """

    def __init__(self, rows: list, terminal_after: int = 200) -> None:
        self.rows = list(rows)
        self.calls = 0
        self.terminal_after = terminal_after

    def __call__(self, home, run_id):
        self.calls += 1
        if self.calls > self.terminal_after:
            return self._terminal_row()
        return self.rows[min(self.calls - 1, len(self.rows) - 1)]

    def _terminal_row(self) -> dict:
        base = next(
            (dict(r) for r in reversed(self.rows) if isinstance(r, dict)),
            {"id": "run-1", "status": "executing", "updated_at": 0.0},
        )
        base["status"] = "published"
        base["verdict"] = base.get("verdict") or "pass"
        base["updated_at"] = float(base.get("updated_at") or 0.0) + 1.0
        return base


# ── SSE parsing ──────────────────────────────────────────────────────────────


def sse_data_events(text: str) -> list[dict]:
    return [
        json.loads(line[len("data:") :].strip())
        for line in text.split("\n")
        if line.startswith("data:")
    ]


def sse_comments(text: str) -> list[str]:
    return [line[1:].strip() for line in text.split("\n") if line.startswith(":")]


def result_kind(result) -> str:
    if not isinstance(result, dict):
        return "?"
    if isinstance(result.get("task"), dict):
        return "task"
    if "statusUpdate" in result:
        return "status-update"
    if "artifactUpdate" in result:
        return "artifact-update"
    if result.get("kind") in ("task", "status-update", "artifact-update"):
        return str(result["kind"])
    return "?"


def state_of(result) -> str | None:
    kind = result_kind(result)
    if kind == "task":
        task = result["task"] if "task" in result else result
        return task.get("status", {}).get("state")
    if kind == "status-update":
        update = result.get("statusUpdate") or result
        return update.get("status", {}).get("state")
    return None


def assert_jsonrpc_envelope(envelope: dict, rpc_id: str) -> None:
    assert envelope.get("jsonrpc") == "2.0", envelope
    assert envelope.get("id") == rpc_id, envelope
    assert ("result" in envelope) ^ ("error" in envelope), envelope


def assert_is_sse(resp) -> None:
    ctype = resp.headers.get("content-type", "")
    assert ctype.startswith("text/event-stream"), f"expected SSE, got {ctype!r}"


def assert_not_sse(resp) -> None:
    ctype = resp.headers.get("content-type", "")
    assert "application/json" in ctype, f"expected application/json, got {ctype!r}"
    assert "text/event-stream" not in ctype, ctype


# ── fixtures and helpers ─────────────────────────────────────────────────────


def _write_config(home: Path, extra: dict | None = None) -> None:
    data = {"enabled": True, "tier": "simple", "skills": [SKILL]}
    if extra:
        data.update(extra)
    path = home / "config" / "a2a.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def spec(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    _write_config(home)
    token, record = apikeys.create_key(home, label="spec", scopes=["*"])

    monkeypatch.setattr(deps, "_default_home", home)
    monkeypatch.setattr(a2a_routes, "_client_is_local", lambda request: True)
    monkeypatch.setattr(
        a2a_routes, "_launch", lambda home, recipe, kickoff: {"ok": True, "run_id": "run-1"}
    )
    monkeypatch.setattr(a2a_routes, "_run_row", lambda home, run_id: None)
    monkeypatch.setattr(a2a_routes, "_read_profile", lambda home, run_id: {})

    clock = VirtualClock()
    _install_virtual_clock(monkeypatch, clock)

    app = FastAPI()
    app.include_router(a2a_routes.router)
    return SimpleNamespace(
        home=home,
        token=token,
        key_id=record["key_id"],
        client=TestClient(app),
        clock=clock,
        monkeypatch=monkeypatch,
    )


def set_rows(spec, rows: list, profile: dict | None = None,
             terminal_after: int = 200) -> RowScript:
    script = RowScript(rows, terminal_after=terminal_after)
    spec.monkeypatch.setattr(a2a_routes, "_run_row", script)
    fixed = profile if profile is not None else {}
    spec.monkeypatch.setattr(a2a_routes, "_read_profile", lambda home, run_id: fixed)
    return script


def put_task(spec, run_id: str, *, key_id: str | None = None,
             context_id: str | None = None, answer_at: str | None = None) -> None:
    store.put_entry(
        spec.home,
        run_id,
        {
            "key_id": key_id or spec.key_id,
            "context_id": context_id or run_id,
            "skill": SKILL,
            "created_at": _iso(0),
            "cancel_requested": False,
        },
    )
    if answer_at is not None:
        assert store.append_answer_event(
            spec.home, run_id, {"at": answer_at, "questions": ["q1"]}
        )


def post_rpc(spec, method: str, params: dict | None = None, *,
             rpc_id: str = RPC_ID, token: str | None = None,
             headers: dict | None = None):
    payload = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        payload["params"] = params
    request_headers = {"Authorization": f"Bearer {token or spec.token}"}
    if headers:
        request_headers.update(headers)
    return spec.client.post("/a2a", json=payload, headers=request_headers)


def send_params(context_id: str = "ctx-42", skill: str | None = None) -> dict:
    message = {"contextId": context_id, "parts": [{"text": "fix the failing parser"}]}
    if skill:
        message["metadata"] = {"skill": skill}
    return {"message": message}


# ── Done When 1 — the v1 streaming sequence ─────────────────────────────────


def test_v1_send_stream_event_sequence(spec):
    set_rows(spec, [None, _row("executing", 10), _row("executing", 12),
                    _row("published", 50, verdict="pass")])
    resp = post_rpc(spec, "SendStreamingMessage", send_params())
    assert resp.status_code == 200
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    for envelope in events:
        assert_jsonrpc_envelope(envelope, RPC_ID)

    kinds = [result_kind(e.get("result")) for e in events]
    assert kinds == ["task", "status-update", "artifact-update", "status-update"], kinds

    first = events[0]["result"]["task"]
    assert first["id"] == "run-1"
    assert first["contextId"] == "ctx-42"
    assert first["status"]["state"] == protocol_mod.TASK_STATE_SUBMITTED

    working = events[1]["result"]["statusUpdate"]
    assert working["taskId"] == "run-1"
    assert working["status"]["state"] == protocol_mod.TASK_STATE_WORKING

    artifact = events[2]["result"]["artifactUpdate"]
    assert artifact["artifact"]["artifactId"] == "run-summary"
    assert artifact["index"] == 0

    done = events[3]["result"]["statusUpdate"]
    assert done["status"]["state"] == protocol_mod.TASK_STATE_COMPLETED


# ── Done When 2 — v0.3 shapes and the final flag ─────────────────────────────


def test_v03_message_stream_shapes_and_final(spec):
    set_rows(spec, [None, _row("executing", 10), _row("executing", 12),
                    _row("published", 50, verdict="pass")])
    resp = post_rpc(spec, "message/stream", send_params())
    assert resp.status_code == 200
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    for envelope in events:
        assert_jsonrpc_envelope(envelope, RPC_ID)

    results = [e.get("result") for e in events]
    kinds = [result_kind(r) for r in results]
    assert kinds == ["task", "status-update", "artifact-update", "status-update"], kinds

    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "submitted"
    assert results[1]["status"]["state"] == "working"
    assert results[1]["taskId"] == "run-1"
    assert results[1]["contextId"] == "ctx-42"
    assert results[1]["final"] is False

    assert results[2]["kind"] == "artifact-update"
    assert results[2]["artifact"]["artifactId"] == "run-summary"
    assert results[2]["lastChunk"] is True

    assert results[3]["status"]["state"] == "completed"
    assert results[3]["final"] is True


# ── Done When 3 — input-required ends the stream with the questions ─────────


def test_input_required_ends_stream_with_questions(spec):
    profile = {"profile_status": "needs_answers", "profile_questions": [QUESTION]}
    set_rows(spec, [None, _row("executing", 10), _row("failed", 20)], profile=profile)
    resp = post_rpc(spec, "SendStreamingMessage", send_params())
    assert resp.status_code == 200
    assert_is_sse(resp)
    events = sse_data_events(resp.text)

    kinds = [result_kind(e.get("result")) for e in events]
    assert "artifact-update" not in kinds, kinds
    last = events[-1]
    assert result_kind(last.get("result")) == "status-update"
    assert state_of(last["result"]) == protocol_mod.TASK_STATE_INPUT_REQUIRED
    assert QUESTION in json.dumps(last["result"])


# ── Done When 4 — no duplicate status events ────────────────────────────────


def test_dedupe_status_updates_while_unchanged(spec):
    set_rows(spec, [None] + [_row("executing", 10)] * 6
             + [_row("published", 70, verdict="pass")])
    resp = post_rpc(spec, "SendStreamingMessage", send_params())
    assert_is_sse(resp)
    events = sse_data_events(resp.text)

    states = [state_of(e.get("result")) for e in events]
    assert len([s for s in states if s == protocol_mod.TASK_STATE_WORKING]) == 1
    assert states == [
        protocol_mod.TASK_STATE_SUBMITTED,
        protocol_mod.TASK_STATE_WORKING,
        None,
        protocol_mod.TASK_STATE_COMPLETED,
    ], states


# ── Done When 5 — SubscribeToTask ───────────────────────────────────────────


def test_subscribe_running_task_streams_from_current_state(spec):
    put_task(spec, "run-7", context_id="ctx-7")
    set_rows(spec, [_row("executing", 10, run_id="run-7"),
                    _row("executing", 12, run_id="run-7"),
                    _row("published", 50, run_id="run-7", verdict="pass")])
    resp = post_rpc(spec, "SubscribeToTask", {"id": "run-7"})
    assert resp.status_code == 200
    assert_is_sse(resp)
    events = sse_data_events(resp.text)

    kinds = [result_kind(e.get("result")) for e in events]
    assert kinds[0] == "task", kinds
    first = events[0]["result"]["task"]
    assert first["id"] == "run-7"
    assert first["contextId"] == "ctx-7"
    assert first["status"]["state"] == protocol_mod.TASK_STATE_WORKING
    assert protocol_mod.TASK_STATE_SUBMITTED not in [
        state_of(e.get("result")) for e in events
    ]
    assert kinds[-2:] == ["artifact-update", "status-update"], kinds
    assert state_of(events[-1]["result"]) == protocol_mod.TASK_STATE_COMPLETED


def test_subscribe_foreign_or_missing_is_plain_task_not_found(spec):
    put_task(spec, "run-f", key_id="someone-elses-key")

    resp = post_rpc(spec, "SubscribeToTask", {"id": "run-f"})
    assert resp.status_code == 200, resp.text
    assert_not_sse(resp)
    body = resp.json()
    assert_jsonrpc_envelope(body, RPC_ID)
    assert body["error"]["code"] == protocol_mod.TASK_NOT_FOUND

    resp = post_rpc(spec, "SubscribeToTask", {"id": "no-such-run"})
    assert resp.status_code == 200, resp.text
    assert_not_sse(resp)
    assert resp.json()["error"]["code"] == protocol_mod.TASK_NOT_FOUND


def test_subscribe_terminal_task_single_error_event(spec):
    put_task(spec, "run-t")
    set_rows(spec, [_row("published", 50, run_id="run-t", verdict="pass")])

    resp = post_rpc(spec, "SubscribeToTask", {"id": "run-t"})
    assert resp.status_code == 200, resp.text
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    assert len(events) == 1, events
    assert_jsonrpc_envelope(events[0], RPC_ID)
    assert events[0]["error"]["code"] == protocol_mod.UNSUPPORTED_OPERATION


# ── Done When 6 — max_stream_seconds cutoff ─────────────────────────────────


def test_max_stream_cutoff_ends_nonfinal(spec):
    max_s, poll_s = 3, 1
    _write_config(spec.home, {"stream_poll_seconds": poll_s, "max_stream_seconds": max_s})
    terminal = {
        protocol_mod.TASK_STATE_COMPLETED,
        protocol_mod.TASK_STATE_FAILED,
        protocol_mod.TASK_STATE_CANCELED,
        protocol_mod.TASK_STATE_REJECTED,
    }

    set_rows(spec, [None, _row("executing", 10)])
    start = len(spec.clock.sleeps)
    resp = post_rpc(spec, "message/stream", send_params())
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    states = [state_of(e.get("result")) for e in events]
    assert not terminal.intersection(s for s in states if s)
    last = events[-1]["result"]
    assert result_kind(last) == "status-update", last
    assert last["status"]["state"] == "working"
    assert last.get("final") is False, last
    assert sum(spec.clock.sleeps[start:]) <= max_s + poll_s + 5

    set_rows(spec, [None, _row("executing", 10)])
    start = len(spec.clock.sleeps)
    resp = post_rpc(spec, "SendStreamingMessage", send_params())
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    states = [state_of(e.get("result")) for e in events]
    assert not terminal.intersection(s for s in states if s)
    last = events[-1]["result"]
    assert result_kind(last) == "status-update", last
    assert last["statusUpdate"]["status"]["state"] == protocol_mod.TASK_STATE_WORKING
    assert sum(spec.clock.sleeps[start:]) <= max_s + poll_s + 5


# ── Contract 3 — keepalive heartbeat ────────────────────────────────────────


def test_keepalive_comment_heartbeat(spec):
    _write_config(spec.home, {"stream_poll_seconds": 1, "max_stream_seconds": 20})
    set_rows(spec, [None, _row("executing", 10)])
    resp = post_rpc(spec, "SendStreamingMessage", send_params())
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    comments = sse_comments(resp.text)

    states = [state_of(e.get("result")) for e in events]
    assert states and states[0] == protocol_mod.TASK_STATE_SUBMITTED, states
    assert all(s in (protocol_mod.TASK_STATE_WORKING, None) for s in states[1:])
    assert protocol_mod.TASK_STATE_WORKING in states
    assert not [s for s in states if s and protocol_mod.is_terminal_state(s)]
    assert any("keepalive" in comment for comment in comments), comments


# ── Done When 7 — pre-stream errors are plain JSON, never SSE ───────────────


def test_pre_stream_errors_are_plain_json(spec):
    params = send_params(skill=SKILL)

    resp = spec.client.post(
        "/a2a", json={"jsonrpc": "2.0", "id": RPC_ID,
                      "method": "SendStreamingMessage", "params": params}
    )
    assert resp.status_code == 401, resp.text
    assert_not_sse(resp)

    resp = spec.client.post(
        "/a2a", json={"jsonrpc": "2.0", "id": RPC_ID,
                      "method": "SendStreamingMessage", "params": params},
        headers={"Authorization": "Bearer mok_000000000000_nope"},
    )
    assert resp.status_code == 401, resp.text
    assert_not_sse(resp)

    narrow, _ = apikeys.create_key(spec.home, label="narrow",
                                   scopes=[f"recipe:not-{SKILL}"])
    resp = post_rpc(spec, "SendStreamingMessage", params, token=narrow)
    assert resp.status_code == 403, resp.text
    assert_not_sse(resp)

    resp = post_rpc(spec, "SendStreamingMessage", {})
    assert resp.status_code == 200, resp.text
    assert_not_sse(resp)
    body = resp.json()
    assert_jsonrpc_envelope(body, RPC_ID)
    assert body["error"]["code"] == protocol_mod.INVALID_PARAMS

    resp = post_rpc(spec, "SendStreamingMessage", params,
                    headers={"a2a-version": "47.0"})
    assert resp.status_code == 200, resp.text
    assert_not_sse(resp)
    body = resp.json()
    assert_jsonrpc_envelope(body, RPC_ID)
    assert body["error"]["code"] == protocol_mod.VERSION_NOT_SUPPORTED


# ── Done When 8 (card half) — capabilities ──────────────────────────────────


def test_card_advertises_streaming_true(spec):
    resp = spec.client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200, resp.text
    capabilities = resp.json()["capabilities"]
    assert capabilities["streaming"] is True, capabilities
    assert capabilities["pushNotifications"] is False, capabilities


# ── Done When 8 (race half) — the post-continuation race ────────────────────


def test_race_answer_event_newer_reads_working(spec):
    ready = {"profile_status": "ready"}
    put_task(spec, "run-r", answer_at=_iso(30))

    set_rows(spec, [_row("failed", 10, run_id="run-r")], profile=ready)
    resp = post_rpc(spec, "GetTask", {"id": "run-r"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["status"]["state"] == protocol_mod.TASK_STATE_WORKING

    set_rows(spec, [_row("failed", 10, run_id="run-r"),
                    _row("failed", 12, run_id="run-r"),
                    _row("published", 50, run_id="run-r", verdict="pass")],
             profile=ready)
    resp = post_rpc(spec, "SubscribeToTask", {"id": "run-r"})
    assert_is_sse(resp)
    events = sse_data_events(resp.text)
    assert events[0]["result"]["task"]["status"]["state"] == protocol_mod.TASK_STATE_WORKING


def test_race_row_updated_past_answer_event_wins(spec):
    ready = {"profile_status": "ready"}
    put_task(spec, "run-w", answer_at=_iso(30))
    set_rows(spec, [_row("failed", 60, run_id="run-w")], profile=ready)
    resp = post_rpc(spec, "GetTask", {"id": "run-w"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["status"]["state"] == protocol_mod.TASK_STATE_FAILED


# ── Done When 9 / contract 4 — config keys ─────────────────────────────────


def test_config_stream_keys_defaults_and_validation(spec, tmp_path):
    def load(extra: dict | None = None):
        home = tmp_path / f"cfg-{len(list(tmp_path.iterdir()))}"
        (home / "config").mkdir(parents=True)
        _write_config(home, extra)
        try:
            return config_mod.load_config(home)
        except config_mod.A2AConfigError:
            return None

    cfg = load()
    assert cfg is not None
    assert cfg.stream_poll_seconds == 2
    assert cfg.max_stream_seconds == 3600

    cfg = load({"stream_poll_seconds": 5, "max_stream_seconds": 600})
    assert cfg is not None
    assert cfg.stream_poll_seconds == 5
    assert cfg.max_stream_seconds == 600

    cfg = load({"stream_poll_seconds": 0})
    assert cfg is None or cfg.stream_poll_seconds >= 1
    cfg = load({"max_stream_seconds": 90000})
    assert cfg is None or cfg.max_stream_seconds <= 86400


def test_config_unknown_key_still_fails_closed(spec):
    _write_config(spec.home, {"definitely_not_a_setting": True})
    with pytest.raises(config_mod.A2AConfigError):
        config_mod.load_config(spec.home)

    resp = spec.client.post(
        "/a2a", json={"jsonrpc": "2.0", "id": RPC_ID,
                      "method": "SendStreamingMessage", "params": send_params()}
    )
    assert resp.status_code == 503, resp.text
    assert_not_sse(resp)
    assert "error" in resp.json()


def test_example_config_lists_new_stream_keys():
    repo_root = Path(mini_ork.__file__).resolve().parents[1]
    text = (repo_root / "config" / "a2a.example.yaml").read_text(encoding="utf-8")
    assert "stream_poll_seconds" in text
    assert "max_stream_seconds" in text


# ── Done When 11 — docs ─────────────────────────────────────────────────────


def test_docs_document_streaming_and_resubscribe():
    repo_root = Path(mini_ork.__file__).resolve().parents[1]
    text = (repo_root / "docs" / "operator" / "a2a.md").read_text(encoding="utf-8")
    assert "streaming" in text.lower()
    assert "SubscribeToTask" in text
    assert "resubscribe" in text.lower()

    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines)
         if line.lstrip().startswith("#") and "not supported" in line.lower()),
        None,
    )
    if start is not None:
        end = start + 1
        while end < len(lines) and not lines[end].lstrip().startswith("#"):
            end += 1
        assert "streaming" not in "\n".join(lines[start:end]).lower()
