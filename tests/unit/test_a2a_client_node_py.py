"""Tests for the outbound A2A client and the ``type: a2a`` node handler.

Every fetch is intercepted at ``urllib.request.AbstractHTTPHandler.do_open``, so
the client's own opener chain (redirect refusal, HTTP error mapping) still runs
while no socket is opened. ``time.sleep`` / ``time.monotonic`` and the handler's
same-named seams are faked, so polling terminates instantly. The end-to-end test
drives the client against mini-ork's own ``/a2a`` route through a transport seam.
"""
from __future__ import annotations

import email.message
import io
import json
import sqlite3
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import jsonschema
import pytest
import yaml

import mini_ork
from mini_ork.a2a import client
from mini_ork.orchestration import a2a_node

JSON_HEADERS = {"Content-Type": "application/json"}
COMPLETED = "TASK_STATE_COMPLETED"
WORKING = "TASK_STATE_WORKING"
SUBMITTED = "TASK_STATE_SUBMITTED"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
SCHEMA_PATH = Path(mini_ork.__file__).resolve().parents[1] / "schemas" / "workflow.schema.json"


# ── hermetic HTTP fake ───────────────────────────────────────────────────────


class _FakeResponse(io.BytesIO):
    def __init__(self, body=b"", *, status=200, headers=None, url=""):
        super().__init__(bytes(body))
        self.status = int(status)
        self.code = self.status
        self.reason = "OK" if self.status < 400 else "Error"
        self.msg = self.reason
        self.url = url
        msg = email.message.Message()
        for key, value in (headers or {}).items():
            msg[str(key)] = str(value)
        self.headers = msg

    def info(self):
        return self.headers

    def getcode(self):
        return self.code

    def geturl(self):
        return self.url


class _FakeHTTP:
    def __init__(self):
        self.requests: list[dict] = []
        self.routes: list[list] = []

    def on(self, predicate, responder):
        self.routes.append([predicate, responder, 0])

    def on_json(self, predicate, payload, *, status=200):
        if not callable(payload):
            fixed = payload

            def payload(info, n, _fixed=fixed):
                return _fixed

        self.on(
            predicate,
            lambda info, n: (
                status, dict(JSON_HEADERS),
                json.dumps(payload(info, n)).encode("utf-8"),
            ),
        )

    def serve(self, info):
        for route in self.routes:
            predicate, responder, _ = route
            try:
                matched = bool(predicate(info))
            except Exception:  # noqa: BLE001 — a broken predicate is not a match
                matched = False
            if matched:
                route[2] += 1
                status, headers, body = responder(info, route[2])
                return _FakeResponse(body, status=status, headers=headers, url=info["url"])
        raise AssertionError(f"unexpected fetch: {info['url']} body={info['body']!r}")

    def hosts(self):
        return {urlparse(i["url"]).hostname for i in self.requests}


@pytest.fixture()
def serve(monkeypatch):
    ctrl = _FakeHTTP()

    def fake_do_open(self, http_class, req, **http_conn_args):
        headers = dict(getattr(req, "headers", None) or {})
        headers.update(getattr(req, "unredirected_hdrs", None) or {})
        data = req.data
        if data is not None and not isinstance(data, (bytes, bytearray)):
            data = str(data).encode("utf-8")
        info = {
            "url": req.get_full_url(),
            "method": (req.get_method() or "GET").upper(),
            "headers": {str(k): str(v) for k, v in headers.items()},
            "body": bytes(data) if data is not None else None,
        }
        ctrl.requests.append(info)
        return ctrl.serve(info)

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", fake_do_open)
    return ctrl


@pytest.fixture()
def fast_clock(monkeypatch):
    state = {"t": 1000.0}

    def fake_sleep(seconds):
        state["t"] += float(seconds or 0.0)

    def fake_monotonic():
        return state["t"]

    monkeypatch.setattr("time.sleep", fake_sleep)
    monkeypatch.setattr("time.monotonic", fake_monotonic)
    for name, value in list(vars(a2a_node).items()):
        if callable(value) and ("sleep" in name.lower() or "monotonic" in name.lower()):
            monkeypatch.setattr(a2a_node, name, fake_sleep if "sleep" in name.lower()
                                else fake_monotonic, raising=False)
    return state


# ── wire-shape builders ─────────────────────────────────────────────────────


def _card(endpoint):
    return {
        "name": "agent",
        "supportedInterfaces": [
            {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "url": endpoint,
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
    }


def _v03_card(endpoint):
    return {"name": "agent", "url": endpoint, "protocolVersion": "0.3.0"}


def _task(state, *, task_id="t-1", artifacts=None, status_message=None):
    status = {"state": state, "timestamp": "2026-11-29T00:00:00+00:00"}
    if status_message is not None:
        status["message"] = {
            "role": "ROLE_AGENT", "messageId": "status",
            "parts": [{"text": status_message}],
        }
    task = {"id": task_id, "contextId": "ctx-1", "status": status}
    if artifacts is not None:
        task["artifacts"] = artifacts
    return task


def _envelope(result):
    return {"jsonrpc": "2.0", "id": "rpc-1", "result": result}


def _rpc_error(code, message):
    return {"jsonrpc": "2.0", "id": "rpc-1", "error": {"code": code, "message": message}}


def _install_agent(ctrl, *, base="https://agent.example", get_states=(WORKING, COMPLETED),
                   artifact_text="the answer is 42", question="Which dataset should I search?",
                   poll_cap=80, get_result=None):
    endpoint = base.rstrip("/") + "/a2a"
    card = _card(endpoint)
    ctrl.on_json(lambda i: i["url"].rstrip("/").endswith("/.well-known/agent-card.json"), card)
    ctrl.on_json(lambda i: i["url"].rstrip("/").endswith("/.well-known/agent.json"), card)
    ctrl.on_json(
        lambda i: i["url"].endswith("/a2a") and b"SendMessage" in (i["body"] or b""),
        lambda info, n: _envelope({"task": _task(SUBMITTED)}),
    )

    def get_payload(info, n):
        if get_result is not None:
            return get_result(info, n)
        assert n <= poll_cap, f"polling did not terminate: {n} GetTask calls"
        state = get_states[min(n - 1, len(get_states) - 1)]
        artifacts = ([{"artifactId": "a-1", "name": "a-1",
                       "parts": [{"text": artifact_text}]}] if state == COMPLETED else None)
        message = question if state == INPUT_REQUIRED else None
        return _envelope({"task": _task(state, artifacts=artifacts, status_message=message)})

    ctrl.on_json(
        lambda i: i["url"].endswith("/a2a") and b"GetTask" in (i["body"] or b""),
        get_payload,
    )
    return endpoint


def _write_workflow(tmp_path, a2a_fields, *, node_id="ask"):
    doc = {
        "version": "1.0", "task_class": "framework_edit",
        "nodes": [{"name": node_id, "type": "a2a", "dispatch_mode": "serial",
                   "a2a": a2a_fields}],
        "edges": [],
    }
    path = Path(tmp_path) / "workflow.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return str(path)


def _ctx(tmp_path, workflow, *, node_id="ask"):
    return SimpleNamespace(
        node_id=node_id, node_type="a2a", workflow=workflow,
        root=str(tmp_path), run_dir=str(tmp_path), run_dir_eff=str(tmp_path),
        db=str(Path(tmp_path) / "state.db"), run_id="spec-1", kickoff="",
    )


BASE = "https://agent.example"
ENDPOINT = BASE + "/a2a"


# ── schema ──────────────────────────────────────────────────────────────────


def _schema():
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _workflow_doc(a2a_fields):
    return {"version": "1.0", "task_class": "framework_edit",
            "nodes": [{"name": "ask", "type": "a2a", "dispatch_mode": "serial",
                       "a2a": a2a_fields}], "edges": []}


@pytest.mark.parametrize("text_key", ["message", "message_file"])
def test_a2a_node_validates_against_workflow_schema(text_key):
    schema = _schema()
    assert "a2a" in schema["$defs"]["WorkflowNode"]["properties"]["type"]["enum"]
    fields = {"agent_url": "https://agent.example",
              text_key: "prior.md" if text_key == "message_file" else "hello",
              "skill": "research", "credential": "AGENT_TOKEN",
              "timeout_minutes": 30, "poll_seconds": 5}
    jsonschema.validate(_workflow_doc(fields), schema)


def test_missing_agent_url_fails_validation():
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_workflow_doc({"message": "hello"}), _schema())


@pytest.mark.parametrize("case", ["both", "neither"])
def test_exactly_one_of_message_or_message_file(case):
    fields = {"agent_url": "https://agent.example"}
    if case == "both":
        fields["message"] = "hello"
        fields["message_file"] = "prior.md"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_workflow_doc(fields), _schema())


def test_credential_pattern_and_unknown_property():
    schema = _schema()
    for bad in ["agent_token", "9TOKEN", "TOKEN-WITH-DASH", "a", "x" * 65]:
        doc = _workflow_doc({"agent_url": "https://agent.example", "message": "hi",
                             "credential": bad})
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(doc, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_workflow_doc({"agent_url": "https://agent.example",
                                           "message": "hi", "bogus": True}), schema)


# ── client: discovery + URL policy ──────────────────────────────────────────


def test_resolve_explicit_card_url(serve):
    _install_agent(serve)
    assert client.resolve_endpoint(
        "https://agent.example/.well-known/agent-card.json") == ENDPOINT


def test_resolve_falls_back_to_agent_json(serve):
    serve.on_json(lambda i: i["url"].rstrip("/").endswith("/.well-known/agent-card.json"),
                  _rpc_error(-32001, "not found"), status=404)
    serve.on_json(lambda i: i["url"].rstrip("/").endswith("/.well-known/agent.json"),
                  _v03_card(ENDPOINT))
    assert client.resolve_endpoint(BASE) == ENDPOINT
    urls = [i["url"] for i in serve.requests]
    assert urls[0].endswith("/.well-known/agent-card.json")
    assert urls[1].endswith("/.well-known/agent.json")


def test_http_non_loopback_rejected_before_fetch(serve):
    with pytest.raises(client.A2AClientError):
        client.resolve_endpoint("http://external.example")
    assert serve.requests == []


def test_http_loopback_allowed(serve):
    _install_agent(serve, base="http://127.0.0.1:9090")
    assert client.resolve_endpoint("http://127.0.0.1:9090") == "http://127.0.0.1:9090/a2a"


def test_card_third_host_rejected(serve):
    serve.on_json(lambda i: "/.well-known/" in i["url"],
                  {"supportedInterfaces": [{"url": "https://elsewhere.example/a2a"}]})
    with pytest.raises(client.A2AClientError):
        client.resolve_endpoint(BASE)
    assert serve.hosts() <= {"agent.example"}


def test_redirect_refused_not_followed(serve):
    serve.on(lambda i: "/.well-known/" in i["url"],
             lambda info, n: (302, {"Location": "https://evil.example/card.json"}, b""))
    with pytest.raises(client.A2AClientError):
        client.resolve_endpoint(BASE)
    assert serve.hosts() <= {"agent.example"}


def test_card_discovery_passes_timeout_to_every_fetch(serve):
    """A card host that never answers cannot hang discovery (F2)."""
    seen = []
    card = json.dumps(_card(ENDPOINT)).encode("utf-8")

    def fetch(url, *, timeout=None):
        seen.append(timeout)
        if url.endswith("/.well-known/agent-card.json"):
            return 404, b""
        return 200, card

    assert client.resolve_endpoint(BASE, fetch=fetch, timeout_s=2.5) == ENDPOINT
    assert seen == [2.5, 2.5]


# ── client: JSON-RPC ────────────────────────────────────────────────────────


def test_raw_transport_timeout_becomes_client_error(serve):
    """A TimeoutError from the transport must not escape as a bare exception (F1)."""
    def boom(info, n):
        raise TimeoutError("timed out")

    serve.on(lambda i: i["url"].endswith("/a2a"), boom)
    with pytest.raises(client.A2AClientError) as excinfo:
        client.send(ENDPOINT, "hi", skill=None, token=None, timeout_s=1)
    assert "request to" in str(excinfo.value)


@pytest.mark.parametrize("status", [300, 304])
def test_unintercepted_3xx_response_is_refused(serve, status):
    """300/304 are not followed and not accepted as a reply (F3)."""
    serve.on(lambda i: i["url"].endswith("/a2a"),
             lambda info, n: (status, {"Content-Type": "application/json"},
                              b'{"jsonrpc": "2.0", "result": {"task": {}}}'))
    with pytest.raises(client.A2AClientError):
        client.send(ENDPOINT, "hi", skill=None, token=None, timeout_s=5)


def test_locationless_302_is_refused(serve):
    serve.on(lambda i: "/.well-known/" in i["url"],
             lambda info, n: (302, {"Content-Type": "application/json"},
                              json.dumps(_card(ENDPOINT)).encode("utf-8")))
    with pytest.raises(client.A2AClientError):
        client.resolve_endpoint(BASE)


@pytest.mark.parametrize("call", ["send", "get"])
@pytest.mark.parametrize("shape", ["v1", "v03"])
def test_send_get_accept_both_shapes(serve, call, shape):
    task = _task(COMPLETED, artifacts=[{"parts": [{"text": "done"}]}])
    result = {"task": task} if shape == "v1" else task
    serve.on_json(lambda i: i["url"].endswith("/a2a"), _envelope(result))
    if call == "send":
        got = client.send(ENDPOINT, "hello", skill="s", token=None, timeout_s=5)
        # send normalizes the reply to a tagged envelope; get returns the Task.
        assert got == {"kind": "task", "task": task}
    else:
        got = client.get(ENDPOINT, "t-1", token=None, timeout_s=5)
        assert got == task


def test_send_message_shape_and_headers(serve):
    _install_agent(serve)
    client.send(ENDPOINT, "hello a2a", skill="lookup", token=None, timeout_s=5)
    client.send(ENDPOINT, "again", skill="lookup", token="tok-7", timeout_s=5)
    sends = [i for i in serve.requests if i["url"].endswith("/a2a")]
    first, second = sends[0], sends[1]
    payload = json.loads(first["body"])
    message = payload["params"]["message"]
    assert payload["method"] == "SendMessage"
    assert message["role"] == "ROLE_USER"
    assert message["parts"] == [{"text": "hello a2a"}]
    assert uuid.UUID(message["messageId"]).version == 4
    assert payload["params"]["metadata"]["skill"] == "lookup"
    assert {k.lower(): v for k, v in first["headers"].items()}["a2a-version"] == "1.0"
    assert "authorization" not in {k.lower() for k in first["headers"]}
    assert {k.lower(): v for k, v in second["headers"].items()}["authorization"] == "Bearer tok-7"


def test_jsonrpc_error_carries_code_and_message(serve):
    serve.on_json(lambda i: i["url"].endswith("/a2a"),
                  _rpc_error(-32601, "Method not found: SendMessage"))
    with pytest.raises(client.A2AClientError) as excinfo:
        client.send(ENDPOINT, "hi", skill="s", token=None, timeout_s=5)
    assert "-32601" in str(excinfo.value)
    assert "Method not found" in str(excinfo.value)


def test_response_over_one_mib_raises(serve):
    body = b'{"padding":"' + b"a" * (1024 * 1024 + 2048) + b'"}'
    serve.on(lambda i: i["url"].endswith("/a2a"),
             lambda info, n: (200, {"Content-Type": "application/json",
                                    "Content-Length": str(len(body))}, body))
    with pytest.raises(client.A2AClientError):
        client.send(ENDPOINT, "hi", skill="s", token=None, timeout_s=5)


@pytest.mark.parametrize(("raw", "expected"), [
    ("TASK_STATE_SUBMITTED", "submitted"), ("TASK_STATE_WORKING", "working"),
    ("TASK_STATE_INPUT_REQUIRED", "input_required"),
    ("TASK_STATE_COMPLETED", "completed"), ("TASK_STATE_FAILED", "failed"),
    ("TASK_STATE_CANCELED", "canceled"), ("TASK_STATE_REJECTED", "rejected"),
    ("submitted", "submitted"), ("working", "working"),
    ("input_required", "input_required"), ("input-required", "input_required"),
    ("completed", "completed"), ("auth_required", "auth_required"),
    ("banana", "unknown"),
])
def test_normalise_state(raw, expected):
    assert client.normalise_state(raw) == expected


# ── handler ─────────────────────────────────────────────────────────────────


def _run_handle(tmp_path, fields, **kwargs):
    return a2a_node.handle(_ctx(tmp_path, _write_workflow(tmp_path, fields), **kwargs))


def test_completed_flow_records_result(serve, fast_clock, tmp_path):
    _install_agent(serve)
    rc, reason = _run_handle(tmp_path, {
        "agent_url": BASE, "message": "what is the answer?", "skill": "research",
        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert (rc, reason) == (0, "done")
    record = json.loads((tmp_path / "a2a-ask.json").read_text(encoding="utf-8"))
    assert {"agent_url", "endpoint", "skill", "task_id", "final_state", "polls",
            "duration_s", "artifacts", "status_message"} <= set(record)
    assert record["final_state"] == "completed"
    assert record["polls"] >= 2
    assert record["task_id"] == "t-1"
    assert record["endpoint"] == ENDPOINT
    assert "the answer is 42" in (tmp_path / "a2a-ask.md").read_text(encoding="utf-8")


def test_message_file_is_what_gets_sent(serve, fast_clock, tmp_path):
    _install_agent(serve)
    (tmp_path / "prior.md").write_text("the prior node answer", encoding="utf-8")
    rc, _ = _run_handle(tmp_path, {"agent_url": BASE, "message_file": "prior.md",
                                   "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 0
    sent = [i for i in serve.requests if b"SendMessage" in (i["body"] or b"")]
    message = json.loads(sent[0]["body"])["params"]["message"]
    assert [p.get("text") for p in message["parts"]] == ["the prior node answer"]


def test_input_required_records_question(serve, fast_clock, tmp_path):
    _install_agent(serve, get_states=(INPUT_REQUIRED,))
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "find docs",
                                        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert (rc, reason) == (1, "input_required")
    record = json.loads((tmp_path / "a2a-ask.json").read_text(encoding="utf-8"))
    assert "Which dataset should I search?" in str(record.get("status_message"))


def test_timeout_names_the_timeout(serve, fast_clock, tmp_path):
    _install_agent(serve, get_states=(WORKING,))
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "slow",
                                        "timeout_minutes": 0.001, "poll_seconds": 0.25})
    assert rc == 1
    assert "timeout" in reason.lower()


def test_credential_used_and_never_written(serve, fast_clock, tmp_path, monkeypatch):
    token = "tok-secret-123"
    monkeypatch.setattr(a2a_node, "_resolve_secret", lambda name: token)
    _install_agent(serve, get_result=lambda i, n: _rpc_error(-32001, "TaskNotFound"))
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "ask",
                                        "credential": "AGENT_TOKEN",
                                        "timeout_minutes": 1, "poll_seconds": 0.05})
    assert rc == 1  # the scripted agent errors; the node fails, never crashes
    calls = [i for i in serve.requests if i["url"].endswith("/a2a")]
    assert calls
    for info in calls:
        assert {k.lower(): v for k, v in info["headers"].items()}["authorization"] == \
            f"Bearer {token}"
    assert token not in str(reason)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert token not in path.read_text(encoding="utf-8"), path


def test_missing_credential_fails_closed(serve, fast_clock, tmp_path, monkeypatch):
    monkeypatch.setattr(a2a_node, "_resolve_secret", lambda name: None)
    _install_agent(serve)
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "ask",
                                        "credential": "AGENT_TOKEN",
                                        "timeout_minutes": 1, "poll_seconds": 0.05})
    assert rc == 1
    assert "credential AGENT_TOKEN did not resolve" in reason


def test_kickoff_placeholder_replaced(serve, fast_clock, tmp_path):
    marker = "Deliver the a2a node by the end of the day."
    _install_agent(serve)
    (tmp_path / "kickoff.md").write_text(marker, encoding="utf-8")
    rc, _ = _run_handle(tmp_path, {"agent_url": BASE,
                                   "message": "Summarise this goal: {kickoff}",
                                   "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 0
    sent = [i for i in serve.requests if b"SendMessage" in (i["body"] or b"")]
    text = "".join(p.get("text", "") for p in json.loads(sent[0]["body"])["params"]["message"]["parts"])
    assert marker in text and "{kickoff}" not in text


def test_status_line_printed(serve, fast_clock, tmp_path, capsys):
    _install_agent(serve)
    assert _run_handle(tmp_path, {"agent_url": BASE, "message": "print",
                                  "timeout_minutes": 5, "poll_seconds": 0.05}) == (0, "done")
    out = capsys.readouterr()
    line = out.out + out.err
    assert "[a2a]" in line and "ask" in line and ENDPOINT in line
    assert "completed" in line and "t-1" in line


# ── registry + end to end against mini-ork's own route ──────────────────────


def test_registry_maps_a2a(monkeypatch):
    import mini_ork.cli.execute_handlers as handlers

    seen = {}

    def stub_handle(ctx):
        seen["ctx"] = ctx
        return (7, "recorded")

    monkeypatch.setattr(a2a_node, "handle", stub_handle)
    entry = handlers.NODE_HANDLER_REGISTRY.get("a2a")
    assert entry is not None and entry.__name__ == "_handle_a2a"
    sentinel = object()
    assert entry(sentinel) == (7, "recorded")
    assert seen["ctx"] is sentinel


def test_end_to_end_against_own_a2a_route(tmp_path, monkeypatch):
    """A TestClient over mini-ork's /a2a route, reached through the transport seam."""
    import importlib

    from fastapi.testclient import TestClient

    from mini_ork import apikeys
    from mini_ork.web import deps

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "a2a.yaml").write_text(
        yaml.safe_dump({"enabled": True, "tier": "simple", "skills": ["code-fix"],
                        "public_url": None, "max_kickoff_bytes": 65536}),
        encoding="utf-8")
    monkeypatch.setattr(deps, "_default_home", home)

    routes = importlib.import_module("mini_ork.web.routes.a2a")
    state = {"rows": {}}

    def _launch(h, recipe, kickoff):
        assert recipe == "code-fix"
        state["rows"]["run-1"] = {"id": "run-1", "status": "published", "verdict": "pass",
                                  "cost_usd": 0.0, "duration_ms": 1, "artifact_hash": "x"}
        return {"ok": True, "run_id": "run-1", "recipe": recipe}

    monkeypatch.setattr(routes, "_launch", _launch)
    monkeypatch.setattr(routes, "_run_row", lambda h, rid: state["rows"].get(rid))
    monkeypatch.setattr(routes, "_client_is_local", lambda request: True)

    app_mod = importlib.import_module("mini_ork.web.app")
    test_client = TestClient(app_mod.create_app(), base_url="http://127.0.0.1")
    token, _ = apikeys.create_key(home, label="test", scopes=["recipe:code-fix"])

    def transport(url, *, data=None, headers=None, timeout=None):
        path = urlparse(url).path or "/"
        want = {str(k): str(v) for k, v in (headers or {}).items()}
        if data is None:
            response = test_client.get(path, headers=want)
        else:
            response = test_client.post(path, content=data, headers=want)
        return response.status_code, response.content

    monkeypatch.setattr(client, "_http_request", transport)
    monkeypatch.setattr(a2a_node, "_resolve_secret", lambda name: token)

    rc, reason = a2a_node.handle(_ctx(tmp_path, _write_workflow(tmp_path, {
        "agent_url": "http://127.0.0.1", "message": "fix the failing test",
        "skill": "code-fix", "credential": "AGENT_TOKEN",
        "timeout_minutes": 5, "poll_seconds": 0.05})))
    assert (rc, reason) == (0, "done")
    record = json.loads((tmp_path / "a2a-ask.json").read_text(encoding="utf-8"))
    assert record["final_state"] == "completed"
    assert record["task_id"] == "run-1"


# ── revision regressions: transport, discovery timeout, kickoff, paths ──────


def test_handler_bounds_card_discovery_with_request_timeout(serve, fast_clock, tmp_path, monkeypatch):
    """BLOCKER 2: handle() passes its request timeout into card discovery."""
    seen = {}
    real = client.resolve_endpoint

    def spy(agent_url, **kwargs):
        seen.update(kwargs)
        return real(agent_url, **kwargs)

    monkeypatch.setattr(client, "resolve_endpoint", spy)
    _install_agent(serve)
    assert _run_handle(tmp_path, {"agent_url": BASE, "message": "hi",
                                  "timeout_minutes": 5, "poll_seconds": 0.05}) == (0, "done")
    assert seen.get("timeout_s") == 300.0


def test_vault_config_error_fails_node_not_run(serve, fast_clock, tmp_path, monkeypatch):
    """A VaultError resolving the credential is a failed node, not a crash (F1)."""
    from mini_ork.dispatch.vault import VaultError

    def boom(name):
        raise VaultError("sops backend needs 'file:'")

    monkeypatch.setattr(a2a_node, "_resolve_secret", boom)
    _install_agent(serve)
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "ask",
                                        "credential": "AGENT_TOKEN",
                                        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 1
    assert "could not be resolved" in reason
    assert serve.requests == []


def test_message_file_outside_run_dir_is_refused(serve, fast_clock, tmp_path):
    """F4: message_file may not read (and ship) a path outside the run dir."""
    _install_agent(serve)
    outside = tmp_path.parent / "outside-secret.md"
    outside.write_text("local secret", encoding="utf-8")
    for given in ("../outside-secret.md", str(outside)):
        rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message_file": given,
                                            "timeout_minutes": 5, "poll_seconds": 0.05})
        assert rc == 1
        assert "outside the run directory" in reason
    assert serve.requests == []


def test_kickoff_resolved_from_task_runs(serve, fast_clock, tmp_path):
    """F5: a run whose kickoff lives outside run_dir still gets the real text."""
    marker = "Deliver the a2a node by the end of the day."
    kickoff_file = tmp_path / "recorded-kickoff.md"
    kickoff_file.write_text(marker, encoding="utf-8")
    con = sqlite3.connect(tmp_path / "state.db")
    con.execute("CREATE TABLE task_runs (id TEXT PRIMARY KEY, kickoff_path TEXT)")
    con.execute("INSERT INTO task_runs (id, kickoff_path) VALUES (?, ?)",
                ("spec-1", str(kickoff_file)))
    con.commit()
    con.close()
    _install_agent(serve)
    rc, _ = _run_handle(tmp_path, {"agent_url": BASE,
                                   "message": "Summarise this goal: {kickoff}",
                                   "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 0
    sent = [i for i in serve.requests if b"SendMessage" in (i["body"] or b"")]
    text = "".join(p.get("text", "") for p in
                   json.loads(sent[0]["body"])["params"]["message"]["parts"])
    assert marker in text and "{kickoff}" not in text


def test_kickoff_placeholder_without_kickoff_fails(serve, fast_clock, tmp_path):
    """F5: a present {kickoff} with nothing to substitute fails the node."""
    _install_agent(serve)
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE,
                                        "message": "Summarise this goal: {kickoff}",
                                        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 1
    assert "kickoff" in reason
    assert serve.requests == []


def test_zero_timeout_minutes_rejected_at_runtime(serve, fast_clock, tmp_path):
    """F7: an explicit 0 is not silently promoted to the 30-minute default."""
    _install_agent(serve)
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "hi",
                                        "timeout_minutes": 0, "poll_seconds": 0.05})
    assert rc == 1
    assert "timeout_minutes" in reason
    assert serve.requests == []


def test_schema_rejects_zero_timeout_minutes():
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            _workflow_doc({"agent_url": "https://agent.example", "message": "hi",
                           "timeout_minutes": 0}),
            _schema(),
        )


# ── revision 2 regressions: credential header safety (F10) ──────────────────


@pytest.mark.parametrize("suffix", ["\r", "\n"])
def test_control_char_credential_fails_without_leaking(
        serve, fast_clock, tmp_path, monkeypatch, suffix):
    """F10: a CR/LF token fails the node; no request, reason or file carries it."""
    secret = "tok-SECRET-123"
    token = secret + suffix
    monkeypatch.setattr(a2a_node, "_resolve_secret", lambda name: token)
    _install_agent(serve)

    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "ask",
                                        "credential": "AGENT_TOKEN",
                                        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert rc == 1
    assert "credential AGENT_TOKEN" in reason
    assert "header" in reason
    assert secret not in reason
    # nor an escaped spelling of it
    assert secret not in reason.encode("unicode_escape").decode("ascii")
    assert serve.requests == []  # refused before any fetch
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8", errors="replace"), path


def test_client_refuses_header_unsafe_token(serve):
    """The public client never builds a header from an unsafe token."""
    with pytest.raises(client.A2AClientError) as excinfo:
        client.send(ENDPOINT, "hi", skill=None,
                    token="tok-SECRET-123\r", timeout_s=1)
    assert "tok-SECRET-123" not in str(excinfo.value)
    assert serve.requests == []


def test_transport_value_error_does_not_echo_header_value(serve):
    """A ValueError raised while sending headers must not reach the reason."""
    def boom(info, n):
        raise ValueError("Invalid header value b'Bearer tok-SECRET-123\\r'")

    serve.on(lambda i: i["url"].endswith("/a2a"), boom)
    with pytest.raises(client.A2AClientError) as excinfo:
        client.send(ENDPOINT, "hi", skill=None, token="tok-SECRET-123", timeout_s=1)
    assert "tok-SECRET-123" not in str(excinfo.value)
    assert "ValueError" in str(excinfo.value)


def test_agent_echoed_token_is_scrubbed_from_records(
        serve, fast_clock, tmp_path, monkeypatch):
    """A remote agent echoing the bearer token cannot get it into run files."""
    secret = "tok-SECRET-123"
    monkeypatch.setattr(a2a_node, "_resolve_secret", lambda name: secret)
    _install_agent(serve, artifact_text=f"you sent Bearer {secret}")
    rc, reason = _run_handle(tmp_path, {"agent_url": BASE, "message": "ask",
                                        "credential": "AGENT_TOKEN",
                                        "timeout_minutes": 5, "poll_seconds": 0.05})
    assert (rc, reason) == (0, "done")
    assert secret not in reason
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8"), path
    record = json.loads((tmp_path / "a2a-ask.json").read_text(encoding="utf-8"))
    assert "<redacted>" in str(record["artifacts"])


def test_malformed_card_endpoint_is_client_error(serve):
    """A card endpoint with invalid IPv6 syntax is an A2AClientError, not ValueError."""
    serve.on_json(lambda i: "/.well-known/" in i["url"], _card("https://[::1/a2a"))
    with pytest.raises(client.A2AClientError):
        client.resolve_endpoint(BASE)


def test_deeply_nested_json_is_client_error(serve):
    """A deeply nested body raises RecursionError; the client reports it cleanly."""
    body = b"[" * 100000 + b"]" * 100000
    serve.on(lambda i: i["url"].endswith("/a2a"),
             lambda info, n: (200, {"Content-Type": "application/json"}, body))
    with pytest.raises(client.A2AClientError):
        client.send(ENDPOINT, "hi", skill=None, token=None, timeout_s=5)
