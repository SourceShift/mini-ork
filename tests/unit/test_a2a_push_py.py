"""Tests for A2A push notifications: URL policy, delivery, routes and card.

Every test is hermetic. The transport, the resolver and the clock are the
module seams on :mod:`mini_ork.a2a.push`, so nothing here touches the network,
real DNS or a real clock. Route tests drive the real ``POST /a2a`` handler with
a fake in-process request and stub the notifier so no background thread polls a
temp home.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import uuid
from pathlib import Path

import pytest

from mini_ork import apikeys
from mini_ork.a2a import card as card_mod
from mini_ork.a2a import push as push_mod
from mini_ork.a2a import store
from mini_ork.a2a.config import A2AConfig, A2AConfigError, load_config
from mini_ork.a2a.protocol import (
    INVALID_PARAMS,
    TASK_NOT_FOUND,
    UNSUPPORTED_OPERATION,
)
from mini_ork.web import deps
from mini_ork.web.routes import a2a as routes

PUBLIC = "93.184.216.34"
HOOK = "https://hooks.example.com/h"
TOKEN = "push-token-1"
TASK = "run-push"


# ── fake DNS ─────────────────────────────────────────────────────────────────


def _entries(ips):
    rows = []
    for ip in ips:
        if ":" in ip:
            rows.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0)))
        else:
            rows.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)))
    return rows


def _install_resolver(monkeypatch, mapping=None):
    real = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        ips = (mapping or {}).get(host, PUBLIC)
        return _entries([ips] if isinstance(ips, str) else ips)

    monkeypatch.setattr(socket, "getaddrinfo", resolve, raising=False)
    for name, value in list(vars(push_mod).items()):
        if value is real or "getaddrinfo" in name.lower():
            monkeypatch.setattr(push_mod, name, resolve, raising=False)


def _cfg(tier="simple", allowed=()):
    return A2AConfig(
        enabled=True,
        tier=tier,
        skills=(),
        public_url=None if tier == "simple" else "https://pub.example",
        max_kickoff_bytes=64,
        push_poll_seconds=5,
        push_allowed_hosts=list(allowed),
    )


# ── fake transport ───────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status=200):
        self.status_code = status
        self.status = status


class FakeTransport:
    def __init__(self, outcomes=None, default=200):
        self.calls = []
        self._outcomes = list(outcomes or [])
        self._default = default

    def __call__(self, url, *args, **kwargs):
        self.calls.append({"url": url, "kwargs": dict(kwargs)})
        outcome = self._outcomes.pop(0) if self._outcomes else self._default
        if isinstance(outcome, BaseException):
            raise outcome
        return _Resp(outcome)

    post = __call__

    def payloads(self):
        out = []
        for call in self.calls:
            body = call["kwargs"].get("data")
            out.append(json.loads(body.decode("utf-8")))
        return out

    def headers(self, index):
        return call_headers(self.calls[index])


def call_headers(call):
    return {str(k).lower(): v for k, v in call["kwargs"].get("headers", {}).items()}


class Rows:
    def __init__(self, task_id):
        self.row = {
            "id": task_id,
            "status": "executing",
            "verdict": None,
            "cost_usd": 0.0,
            "duration_ms": 5,
            "artifact_hash": "abc123",
            "updated_at": 100,
        }

    def published(self):
        self.row = dict(self.row, status="published", updated_at=200)

    def __call__(self, *args, **kwargs):
        return dict(self.row)


def _patch_run_row(monkeypatch, rows):
    monkeypatch.setattr(routes, "_run_row", rows, raising=False)
    for name in dir(push_mod):
        if "run_row" in name.lower():
            monkeypatch.setattr(push_mod, name, rows, raising=False)


def _make_home(monkeypatch, tmp_path, text=None):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(
        text or "enabled: true\ntier: simple\nskills: [code-fix]\n",
        encoding="utf-8",
    )
    _install_resolver(monkeypatch)
    return home


def _seed(home, task_id, configs, version="1.0"):
    store.put_entry(
        home,
        task_id,
        {
            "key_id": "k1",
            "context_id": task_id,
            "skill": "code-fix",
            "created_at": "2026-11-29T00:00:00+00:00",
            "cancel_requested": False,
            "a2a_version": version,
            "push_configs": configs,
        },
    )


def _stored(home, task_id):
    return (store.get_entry(home, task_id) or {}).get("push_configs") or []


# ── Done-When 2, 3, 4: URL policy ───────────────────────────────────────────


def test_simple_tier_accepts_https_and_loopback_http(monkeypatch):
    _install_resolver(monkeypatch)
    for url in (
        "https://example.com/hook",
        "http://127.0.0.1:9/hook",
        "http://localhost:9/hook",
        "http://[::1]:9/hook",
    ):
        push_mod.check_push_url(url, _cfg("simple"))


def test_simple_tier_refuses_public_http(monkeypatch):
    _install_resolver(monkeypatch)
    with pytest.raises(push_mod.PushUrlError):
        push_mod.check_push_url("http://example.com/hook", _cfg("simple"))


def test_userinfo_is_refused(monkeypatch):
    _install_resolver(monkeypatch)
    with pytest.raises(push_mod.PushUrlError):
        push_mod.check_push_url("https://user:secret@example.com/h", _cfg("simple"))


def test_allowed_hosts_restrict_the_host(monkeypatch):
    _install_resolver(monkeypatch)
    cfg = _cfg("simple", allowed=["hooks.example.com"])
    push_mod.check_push_url("https://hooks.example.com/h", cfg)
    with pytest.raises(push_mod.PushUrlError):
        push_mod.check_push_url("https://other.example.com/h", cfg)


@pytest.mark.parametrize(
    "ips",
    [
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["::1"],
        [PUBLIC, "10.0.0.5"],
        ["100.64.0.1"],
        ["192.0.2.10"],
    ],
    ids=["private", "link-local", "loopback-v6", "mixed", "cgnat", "documentation"],
)
def test_secure_tier_refuses_non_public_resolution(monkeypatch, ips):
    _install_resolver(monkeypatch, {"bad.example": ips})
    with pytest.raises(push_mod.PushUrlError):
        push_mod.check_push_url("https://bad.example/h", _cfg("secure"))


def test_secure_tier_accepts_public_and_refuses_http(monkeypatch):
    _install_resolver(monkeypatch)
    push_mod.check_push_url("https://pub.example/h", _cfg("secure"))
    with pytest.raises(push_mod.PushUrlError):
        push_mod.check_push_url("http://pub.example/h", _cfg("secure"))


# ── Done-When 13: config keys and docs ──────────────────────────────────────


def _write_config(root, text):
    home = Path(root) / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(text, encoding="utf-8")
    return home


def test_config_defaults_and_parsing(tmp_path):
    defaults = load_config(_write_config(tmp_path / "a", "enabled: false\n"))
    assert defaults.push_poll_seconds == 5
    assert not defaults.push_allowed_hosts

    parsed = load_config(
        _write_config(
            tmp_path / "b",
            "enabled: false\npush_poll_seconds: 7\n"
            "push_allowed_hosts:\n  - hooks.example.com\n",
        )
    )
    assert parsed.push_poll_seconds == 7
    assert "hooks.example.com" in parsed.push_allowed_hosts


def test_config_push_poll_seconds_minimum(tmp_path):
    with pytest.raises(A2AConfigError):
        load_config(_write_config(tmp_path, "enabled: false\npush_poll_seconds: 0\n"))


def test_example_config_and_docs_carry_the_push_surface():
    text = Path("config/a2a.example.yaml").read_text(encoding="utf-8")
    assert "push_poll_seconds" in text
    assert "push_allowed_hosts" in text

    docs = Path("docs/operator/a2a.md").read_text(encoding="utf-8")
    assert "CreateTaskPushNotificationConfig" in docs
    assert "tasks/pushNotificationConfig/set" in docs
    assert "X-A2A-Notification-Token" in docs
    lowered = docs.lower()
    assert "simple" in lowered and "secure" in lowered
    assert "backoff" in lowered
    assert "disabled" in lowered


# ── Done-When 10: the card ──────────────────────────────────────────────────


def test_card_advertises_push_notifications(tmp_path):
    card = card_mod.build_agent_card(tmp_path, _cfg(), "http://127.0.0.1:8000/")
    assert card["capabilities"]["pushNotifications"] is True


# ── route harness ───────────────────────────────────────────────────────────


class _LocalClient:
    host = "127.0.0.1"
    port = 50000


class _FakeRequest:
    def __init__(self, payload, token=None):
        self.headers = {"authorization": f"Bearer {token}"} if token else {}
        self.client = _LocalClient()
        self._body = json.dumps(payload).encode("utf-8")
        self.base_url = "http://127.0.0.1:8000/"

    async def body(self):
        return self._body


def _setup(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(
        "enabled: true\ntier: simple\nskills: [code-fix]\n", encoding="utf-8"
    )
    token, record = apikeys.create_key(home, label="push", scopes=["*"])
    monkeypatch.setattr(deps, "_default_home", home, raising=False)
    _install_resolver(monkeypatch)
    kicker = []
    monkeypatch.setattr(
        push_mod, "ensure_notifier", lambda *a, **k: kicker.append(a), raising=False
    )
    return home, token, record["key_id"], kicker


def _call(token, method, params):
    request = _FakeRequest(
        {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}, token
    )
    response = asyncio.run(routes.jsonrpc(request))
    return json.loads(bytes(response.body).decode("utf-8"))


def _seed_owned(home, key_id, configs=None, version="1.0"):
    entry = {
        "key_id": key_id,
        "context_id": TASK,
        "skill": "code-fix",
        "created_at": "2026-11-29T00:00:00+00:00",
        "cancel_requested": False,
        "a2a_version": version,
    }
    if configs is not None:
        entry["push_configs"] = configs
    store.put_entry(home, TASK, entry)


def _code(envelope):
    return (envelope.get("error") or {}).get("code")


# ── Done-When 1: CRUD, ownership and terminality ────────────────────────────


def test_crud_roundtrip_v1_without_echoing_token(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)

    created = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK, "token": TOKEN}},
    )
    assert _code(created) is None, created
    config = created["result"]["pushNotificationConfig"]
    config_id = config["id"]
    assert config["url"] == HOOK
    assert "token" not in config
    assert TOKEN not in json.dumps(created)

    got = _call(token, "GetTaskPushNotificationConfig", {"taskId": TASK, "id": config_id})
    assert _code(got) is None and config_id in json.dumps(got["result"])
    assert TOKEN not in json.dumps(got)

    listed = _call(token, "ListTaskPushNotificationConfigs", {"taskId": TASK})
    assert _code(listed) is None and config_id in json.dumps(listed["result"])

    deleted = _call(
        token, "DeleteTaskPushNotificationConfig", {"taskId": TASK, "id": config_id}
    )
    assert _code(deleted) is None and deleted["result"] == {}
    assert config_id not in json.dumps(
        _call(token, "ListTaskPushNotificationConfigs", {"taskId": TASK})["result"]
    )


def test_crud_roundtrip_v03_names(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)

    created = _call(
        token,
        "tasks/pushNotificationConfig/set",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}},
    )
    config_id = created["result"]["pushNotificationConfig"]["id"]
    got = _call(token, "tasks/pushNotificationConfig/get", {"taskId": TASK, "id": config_id})
    assert _code(got) is None and config_id in json.dumps(got["result"])
    deleted = _call(
        token, "tasks/pushNotificationConfig/delete", {"taskId": TASK, "id": config_id}
    )
    assert deleted["result"] == {}


def test_config_nested_shape_and_uuid_id(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)

    created = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "config": {"url": HOOK, "token": TOKEN}},
    )
    assert _code(created) is None, created
    config_id = created["result"]["pushNotificationConfig"]["id"]
    assert re.fullmatch(r"[0-9a-f]{32}", config_id)
    assert uuid.UUID(config_id).version == 4
    assert TOKEN not in json.dumps(created)


@pytest.mark.parametrize(
    "method,params",
    [
        ("CreateTaskPushNotificationConfig", {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}}),
        ("tasks/pushNotificationConfig/set", {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}}),
        ("GetTaskPushNotificationConfig", {"taskId": TASK, "id": "c1"}),
        ("tasks/pushNotificationConfig/get", {"taskId": TASK, "id": "c1"}),
        ("ListTaskPushNotificationConfigs", {"taskId": TASK}),
        ("tasks/pushNotificationConfig/list", {"taskId": TASK}),
        ("DeleteTaskPushNotificationConfig", {"taskId": TASK, "id": "c1"}),
        ("tasks/pushNotificationConfig/delete", {"taskId": TASK, "id": "c1"}),
    ],
)
def test_foreign_key_gets_task_not_found(monkeypatch, tmp_path, method, params):
    home, _owner_token, owner_key, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, owner_key, configs=[{"id": "c1", "url": HOOK}])
    stranger, _ = apikeys.create_key(home, label="stranger", scopes=["*"])
    assert _code(_call(stranger, method, params)) == TASK_NOT_FOUND


def test_terminal_task_create_gets_unsupported(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)
    monkeypatch.setattr(
        routes,
        "_run_row",
        lambda home, run_id: {"id": run_id, "status": "published", "updated_at": 200},
        raising=False,
    )
    envelope = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}},
    )
    assert _code(envelope) == UNSUPPORTED_OPERATION


# ── Done-When 9 and limits ──────────────────────────────────────────────────


def test_sixth_config_is_refused(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id, configs=[{"id": f"c{i}", "url": HOOK} for i in range(5)])
    envelope = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}},
    )
    assert _code(envelope) == INVALID_PARAMS


@pytest.mark.parametrize(
    "value,refused",
    [("x" * 257, True), ("x" * 256, False), ("bad\x01token", True)],
    ids=["too-long", "max-length", "non-printable"],
)
def test_token_is_bounded_printable_ascii(monkeypatch, tmp_path, value, refused):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)
    envelope = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK, "token": value}},
    )
    if refused:
        assert _code(envelope) == INVALID_PARAMS
    else:
        assert _code(envelope) is None
        assert value not in json.dumps(envelope)


def test_disallowed_url_is_refused(monkeypatch, tmp_path):
    home, token, key_id, _ = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)
    envelope = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": "http://example.com/hook"}},
    )
    assert _code(envelope) == INVALID_PARAMS


def test_create_kicks_the_notifier(monkeypatch, tmp_path):
    home, token, key_id, kicker = _setup(monkeypatch, tmp_path)
    _seed_owned(home, key_id)
    envelope = _call(
        token,
        "CreateTaskPushNotificationConfig",
        {"taskId": TASK, "pushNotificationConfig": {"url": HOOK}},
    )
    assert _code(envelope) is None
    assert len(kicker) == 1


# ── Done-When 8: the inline config ──────────────────────────────────────────


def test_inline_config_on_send_registers(monkeypatch, tmp_path):
    home, token, _key_id, _ = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        routes,
        "_launch",
        lambda home, recipe, kickoff: {"ok": True, "run_id": "run-inline"},
        raising=False,
    )
    envelope = _call(
        token,
        "SendMessage",
        {
            "message": {"parts": [{"text": "run it"}], "metadata": {"skill": "code-fix"}},
            "configuration": {"pushNotificationConfig": {"url": HOOK, "token": TOKEN}},
        },
    )
    assert _code(envelope) is None, envelope
    assert envelope["result"]["task"]["id"] == "run-inline"
    assert TOKEN not in json.dumps(envelope)
    configs = _stored(home, "run-inline")
    assert len(configs) == 1
    assert configs[0]["url"] == HOOK
    assert configs[0]["token"] == TOKEN


# ── Done-When 5, 6, 7: delivery ─────────────────────────────────────────────


def test_delivery_sequence_and_config_removal(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    rows = Rows(TASK)
    _patch_run_row(monkeypatch, rows)
    _seed(home, TASK, [{"id": "c1", "url": HOOK, "token": TOKEN}])
    transport = FakeTransport()

    first = push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert len(transport.calls) == 1
    assert transport.payloads()[0]["statusUpdate"]["status"]["state"] == "TASK_STATE_WORKING"

    rows.published()
    last = push_mod.deliver_due(home, now=1001.0, transport=transport)
    assert len(transport.calls) == 3
    payloads = transport.payloads()
    assert "artifactUpdate" in payloads[1]
    assert payloads[2]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"

    for index in range(3):
        headers = transport.headers(index)
        assert headers["x-a2a-notification-token"] == TOKEN
        assert "application/json" in headers["content-type"].lower()

    for record in first + last:
        assert {"task_id", "config_id", "status", "attempt"} <= set(record)
        assert TOKEN not in json.dumps(record)
    assert not _stored(home, TASK)


def test_no_duplicate_post_while_unchanged(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport()

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    push_mod.deliver_due(home, now=1001.0, transport=transport)
    push_mod.deliver_due(home, now=1002.0, transport=transport)
    assert len(transport.calls) == 1


def test_v03_update_shapes(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    rows = Rows(TASK)
    _patch_run_row(monkeypatch, rows)
    _seed(home, TASK, [{"id": "c1", "url": HOOK}], version="0.3")
    transport = FakeTransport()

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    first = transport.payloads()[0]
    assert first["kind"] == "status-update"
    assert "final" in first

    rows.published()
    push_mod.deliver_due(home, now=1001.0, transport=transport)
    payloads = transport.payloads()
    assert any(p.get("kind") == "artifact-update" for p in payloads[1:])
    assert payloads[-1]["status"]["state"] == "completed"


def test_eight_failures_disable_with_doubling_backoff(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport(default=500)

    clock = 1000.0
    attempts = []

    def deliver(now):
        records = push_mod.deliver_due(home, now=now, transport=transport)
        attempts.extend(record["attempt"] for record in records)

    deliver(clock)
    assert len(transport.calls) == 1
    for count, gap in zip(range(2, 9), [5, 10, 20, 40, 80, 160, 320]):
        deliver(clock + gap - 0.5)
        assert len(transport.calls) == count - 1, "not due before the gap"
        clock += gap + 0.1
        deliver(clock)
        assert len(transport.calls) == count, f"attempt {count} due after {gap}s"

    assert len(attempts) == 8
    config = _stored(home, TASK)[0]
    assert isinstance(config.get("disabled"), str) and config["disabled"].strip()

    deliver(clock + 100000.0)
    assert len(transport.calls) == 8, "a disabled config is never retried"


def test_post_timeout_and_no_redirects(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport()

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    kwargs = transport.calls[0]["kwargs"]
    assert kwargs["timeout"] == 10
    assert kwargs["allow_redirects"] is False


def test_transport_error_retries_on_a_later_pass(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport(outcomes=[RuntimeError("net down"), 200])

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert len(transport.calls) == 1
    push_mod.deliver_due(home, now=1004.9, transport=transport)
    assert len(transport.calls) == 1
    push_mod.deliver_due(home, now=1005.5, transport=transport)
    assert len(transport.calls) == 2
    assert not _stored(home, TASK)[0].get("disabled")


def test_allowed_hosts_restricts_delivery(monkeypatch, tmp_path):
    home = _make_home(
        monkeypatch,
        tmp_path,
        text="enabled: true\ntier: simple\nskills: [code-fix]\n"
        "push_allowed_hosts:\n  - other.example.com\n",
    )
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport()
    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert len(transport.calls) == 0


def test_delivery_rechecks_resolution(monkeypatch, tmp_path):
    monkeypatch.setattr(apikeys, "load_tier", lambda home: "secure", raising=False)
    holder = {"ips": [PUBLIC]}

    def resolve(host, *args, **kwargs):
        return _entries(holder["ips"])

    _install_resolver(monkeypatch, {})
    monkeypatch.setattr(socket, "getaddrinfo", resolve, raising=False)
    for name, value in list(vars(push_mod).items()):
        if "getaddrinfo" in name.lower():
            monkeypatch.setattr(push_mod, name, resolve, raising=False)

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(
        "enabled: true\ntier: secure\npublic_url: https://pub.example\nskills: []\n",
        encoding="utf-8",
    )
    push_mod.check_push_url(HOOK, load_config(home))

    holder["ips"] = ["10.0.0.5"]
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "c1", "url": HOOK}])
    transport = FakeTransport()
    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert len(transport.calls) == 0


# ── write-back must not undo a concurrent create or delete ──────────────────


def _mutate_store(home, mutate):
    store.mutate_entry(home, TASK, mutate)


def test_create_during_pass_is_kept(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "A", "url": HOOK}])
    fired = {"done": False}

    def transport(url, *args, **kwargs):
        if not fired["done"]:
            fired["done"] = True

            def mutate(entry):
                entry["push_configs"].append({"id": "B", "url": HOOK})

            _mutate_store(home, mutate)
        return _Resp(200)

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert [config["id"] for config in _stored(home, TASK)] == ["A", "B"]


def test_delete_during_pass_stays_deleted(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    _patch_run_row(monkeypatch, Rows(TASK))
    _seed(home, TASK, [{"id": "A", "url": HOOK, "token": TOKEN}])
    calls = []

    def transport(url, *args, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            _mutate_store(home, lambda entry: entry.update(push_configs=[]))
        return _Resp(200)

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert _stored(home, TASK) == []
    # The deleted webhook must never be contacted again, token included.
    push_mod.deliver_due(home, now=1001.0, transport=transport)
    assert len(calls) == 1


def test_disabled_config_is_removed_on_a_terminal_task(monkeypatch, tmp_path):
    home = _make_home(monkeypatch, tmp_path)
    rows = Rows(TASK)
    _patch_run_row(monkeypatch, rows)
    rows.published()
    _seed(
        home,
        TASK,
        [{"id": "A", "url": HOOK, "disabled": "disabled after 8 failures"}],
    )
    transport = FakeTransport()

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert transport.calls == []
    assert _stored(home, TASK) == []


def test_failed_status_after_artifact_does_not_resend_the_artifact(
    monkeypatch, tmp_path
):
    home = _make_home(monkeypatch, tmp_path)
    rows = Rows(TASK)
    _patch_run_row(monkeypatch, rows)
    rows.published()
    _seed(home, TASK, [{"id": "A", "url": HOOK}])
    transport = FakeTransport(outcomes=[200, 500])

    push_mod.deliver_due(home, now=1000.0, transport=transport)
    assert len(transport.calls) == 2
    push_mod.deliver_due(home, now=1005.5, transport=transport)
    assert len(transport.calls) == 3
    retried = transport.payloads()[2]
    assert "artifactUpdate" not in retried
    assert retried["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


# ── Done-When 11: one notifier thread ───────────────────────────────────────


def test_ensure_notifier_started_twice_runs_one_thread(tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(
        "enabled: true\ntier: simple\nskills: []\n", encoding="utf-8"
    )
    push_mod._notifier_halt.clear()
    push_mod._notifier_thread = None
    before = {thread.ident for thread in threading.enumerate()}
    try:
        push_mod.ensure_notifier(home)
        push_mod.ensure_notifier(home)
        new = [
            thread
            for thread in threading.enumerate()
            if thread.ident not in before and thread.is_alive()
        ]
        assert len(new) == 1
        assert new[0].daemon is True
    finally:
        push_mod._notifier_halt.set()
        if push_mod._notifier_thread is not None:
            push_mod._notifier_thread.join(timeout=2)
        push_mod._notifier_thread = None
        push_mod._notifier_halt.clear()
