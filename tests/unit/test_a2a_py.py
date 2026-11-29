"""Tests for the A2A server: config, Agent Card, auth, JSON-RPC, task store.

Every test is hermetic. A tmp home per test holds the A2A config and — where a
test needs one — a real API key minted through ``mini_ork.apikeys``. The four
request seams (``_launch`` / ``_run_row`` / ``_stop`` / ``_client_is_local``) are
monkeypatched, so no run is launched, no model is called and no network is
touched. The bearer token never appears in a response body.
"""

from __future__ import annotations

import importlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from mini_ork import apikeys
from mini_ork.web import deps

# ── helpers ──────────────────────────────────────────────────────────────────


def _write_a2a_config(home: Path, **overrides) -> None:
    cfg = {
        "enabled": True,
        "tier": "simple",
        "skills": ["code-fix"],
        "public_url": None,
        "max_kickoff_bytes": 65536,
    }
    cfg.update(overrides)
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "a2a.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def _remove_a2a_config(home: Path) -> None:
    target = home / "config" / "a2a.yaml"
    if target.exists():
        target.unlink()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _FakeVaultEnv:
    """Stands in for the vault chain behind ``mini_ork.apikeys._vault_env``."""

    def protection_gap(self):
        return None

    def resolve(self, name):
        return "test-pepper" if name == "MO_APIKEY_PEPPER" else None


def _mint(home: Path, scopes):
    return apikeys.create_key(home, label="test", scopes=list(scopes))


def _message(parts, *, metadata=None, msg_metadata=None, context_id=None, task_id=None):
    message = {"role": "user", "parts": parts, "messageId": "m1", "kind": "message"}
    if msg_metadata is not None:
        message["metadata"] = msg_metadata
    if context_id is not None:
        message["contextId"] = context_id
    if task_id is not None:
        message["taskId"] = task_id
    params = {"message": message}
    if metadata is not None:
        params["metadata"] = metadata
    return params


def _text_params(text="fix the failing test", **kw):
    return _message([{"kind": "text", "text": text}], **kw)


def _rpc(method, params=None, rpc_id=1):
    body = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def _row(rid, status):
    return {
        "id": rid,
        "status": status,
        "verdict": "pass" if status == "published" else "fail",
        "cost_usd": 0.25,
        "duration_ms": 4321,
        "artifact_hash": "deadbeef",
    }


def _write_profile(home: Path, rid: str, profile: dict) -> None:
    run_dir = home / "runs" / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_profile.json").write_text(json.dumps(profile), encoding="utf-8")


def _store_path(home: Path) -> Path:
    return home / "a2a" / "tasks.json"


def _read_store(home: Path) -> dict:
    return json.loads(_store_path(home).read_text(encoding="utf-8"))


def _write_store(home: Path, store: dict) -> None:
    _store_path(home).write_text(json.dumps(store), encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    bare = tmp_path / "home"
    bare.mkdir()
    monkeypatch.setattr(deps, "_default_home", bare)
    return bare


@pytest.fixture()
def a2a(home, monkeypatch):
    routes = importlib.import_module("mini_ork.web.routes.a2a")
    state = {"rows": {}, "local": True, "launch": [], "stop": []}

    def _launch(h, recipe, kickoff):
        state["launch"].append((Path(h), recipe, kickoff))
        rid = f"run-{len(state['launch'])}"
        return {"ok": True, "run_id": rid, "recipe": recipe}

    def _run_row(h, run_id):
        return state["rows"].get(run_id)

    def _stop(h, run_id):
        state["stop"].append((Path(h), run_id))
        return {"ok": True, "task_run_id": run_id, "action": "stop"}

    monkeypatch.setattr(routes, "_launch", _launch)
    monkeypatch.setattr(routes, "_run_row", _run_row)
    monkeypatch.setattr(routes, "_stop", _stop)
    monkeypatch.setattr(routes, "_client_is_local", lambda request: state["local"])
    _write_a2a_config(home)
    app_mod = importlib.import_module("mini_ork.web.app")
    client = TestClient(app_mod.create_app())
    return SimpleNamespace(client=client, state=state, routes=routes)


@pytest.fixture()
def key(home):
    return _mint(home, ["recipe:code-fix"])


def _send(a2a, token, params, method="SendMessage"):
    return a2a.client.post("/a2a", json=_rpc(method, params), headers=_auth(token))


def _send_text(a2a, token, text="fix the failing test", method="SendMessage", **kw):
    return _send(a2a, token, _text_params(text, **kw), method=method)


def _submitted(a2a, token, **kw) -> dict:
    resp = _send_text(a2a, token, **kw)
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]["task"]


def _error(resp) -> dict:
    return resp.json()["error"]


# ── enablement (fail closed) ─────────────────────────────────────────────────


def test_disabled_when_config_absent(a2a, home):
    _remove_a2a_config(home)
    card = a2a.client.get("/.well-known/agent-card.json")
    assert card.status_code == 404
    assert card.json()["error"] == "a2a not enabled"
    post = a2a.client.post("/a2a", json=_rpc("SendMessage", {}))
    assert post.status_code == 404
    assert post.json()["error"] == "a2a not enabled"


def test_disabled_when_enabled_not_true(a2a, home):
    _write_a2a_config(home, enabled=False)
    assert a2a.client.get("/.well-known/agent-card.json").status_code == 404
    assert a2a.client.post("/a2a", json=_rpc("GetTask", {"id": "x"})).status_code == 404


def test_unknown_tier_is_503(a2a, home):
    _write_a2a_config(home, tier="weird")
    assert a2a.client.get("/.well-known/agent-card.json").status_code == 503


def test_unknown_config_key_is_503(a2a, home):
    _write_a2a_config(home, bogus_setting="yes")
    resp = a2a.client.get("/.well-known/agent-card.json")
    assert resp.status_code == 503
    assert "error" in resp.json()


def test_load_config_rejects_unknown_tier(home):
    _write_a2a_config(home, tier="weird")
    config_mod = importlib.import_module("mini_ork.a2a.config")
    with pytest.raises(config_mod.A2AConfigError):
        config_mod.load_config(home)


def test_skill_missing_from_catalog_is_503(a2a, home):
    _write_a2a_config(home, skills=["no-such-recipe-xyz"])
    card = a2a.client.get("/.well-known/agent-card.json")
    assert card.status_code == 503
    post = a2a.client.post("/a2a", json=_rpc("SendMessage", {}))
    assert post.status_code == 503


# ── Agent Card ───────────────────────────────────────────────────────────────


def test_card_has_required_v1_fields(a2a):
    card = a2a.client.get("/.well-known/agent-card.json").json()
    for field in (
        "name", "description", "supportedInterfaces", "version",
        "capabilities", "defaultInputModes", "defaultOutputModes", "skills",
    ):
        assert field in card
    # The card's `version` is the agent's version (mini-ork's), not the
    # protocol's — that one lives on each supportedInterfaces entry.
    from mini_ork.version import __version__

    assert card["version"] == __version__


def test_card_skill_is_catalog_recipe(a2a, home):
    import mini_ork.recipes_catalog as recipes_catalog

    entry = recipes_catalog.find_recipe("code-fix", home)
    assert entry is not None
    card = a2a.client.get("/.well-known/agent-card.json").json()
    assert len(card["skills"]) == 1
    skill = card["skills"][0]
    assert skill["id"] == "code-fix"
    assert skill["description"] == entry.description
    assert isinstance(skill["tags"], list)
    assert skill["inputModes"] == ["text/plain"]
    assert skill["outputModes"] == ["application/json", "text/plain"]
    assert card["supportedInterfaces"][0]["url"].endswith("/a2a")


def test_card_capabilities_and_interface(a2a):
    card = a2a.client.get("/.well-known/agent-card.json").json()
    assert card["capabilities"] == {"streaming": True, "pushNotifications": False}
    entry = card["supportedInterfaces"][0]
    assert entry["protocolBinding"] == "JSONRPC"
    assert entry["protocolVersion"] == "1.0"


def test_card_v03_compat_and_security(a2a):
    card = a2a.client.get("/.well-known/agent-card.json").json()
    assert card["url"].endswith("/a2a")
    assert card["protocolVersion"] == "0.3.0"
    assert card["preferredTransport"] == "JSONRPC"
    assert (
        card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"]
        == "Bearer"
    )


def test_legacy_agent_json_same_body(a2a):
    v1 = a2a.client.get("/.well-known/agent-card.json")
    legacy = a2a.client.get("/.well-known/agent.json")
    assert legacy.status_code == 200
    assert legacy.json() == v1.json()


def test_card_is_public(a2a):
    resp = a2a.client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200
    assert "skills" in resp.json()


# ── auth ─────────────────────────────────────────────────────────────────────


def test_auth_missing_key_401(a2a):
    resp = a2a.client.post("/a2a", json=_rpc("SendMessage", _text_params()))
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate", "").startswith("Bearer")


def test_auth_wrong_scope_403_and_token_hidden(a2a, home):
    token, _ = _mint(home, ["recipe:docs"])
    resp = a2a.client.post(
        "/a2a", json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        headers=_auth(token),
    )
    assert resp.status_code == 403
    assert token not in resp.text


def test_auth_revoked_key_401(a2a, home):
    token, record = _mint(home, ["recipe:code-fix"])
    apikeys.revoke_key(home, record["key_id"])
    resp = a2a.client.post(
        "/a2a", json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        headers=_auth(token),
    )
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate", "").startswith("Bearer")
    assert token not in resp.text


def test_auth_key_config_error_is_503(a2a, home, monkeypatch):
    """A secure key tier whose vault chain is unprotected fails closed as 503."""

    class _GapVault:
        def protection_gap(self):
            return "no protected backend"

        def resolve(self, name):
            return None

    monkeypatch.setattr(apikeys, "_vault_env", lambda: _GapVault())
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "apikeys.yaml").write_text("tier: secure\n", encoding="utf-8")
    token = "mok_000000000000_" + "A" * 43
    resp = a2a.client.post(
        "/a2a", json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        headers=_auth(token),
    )
    assert resp.status_code == 503
    assert token not in resp.text


# ── SendMessage ──────────────────────────────────────────────────────────────


def test_sendmessage_launches_and_submits(a2a, home, key):
    token, _ = key
    resp = _send_text(a2a, token, "fix the failing test", metadata={"skill": "code-fix"})
    assert resp.status_code == 200
    task = resp.json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert len(a2a.state["launch"]) == 1
    launch_home, recipe, kickoff = a2a.state["launch"][0]
    assert launch_home == home
    assert recipe == "code-fix"
    assert kickoff == "fix the failing test"
    assert task["id"] == "run-1"
    assert task["contextId"] == "run-1"


def test_message_send_returns_task_directly(a2a, key):
    token, _ = key
    result = _send_text(
        a2a, token, "v0.3", method="message/send", metadata={"skill": "code-fix"}
    ).json()["result"]
    assert result["kind"] == "task"
    assert result["status"]["state"] == "submitted"
    assert result["id"] == "run-1"


def test_text_parts_joined_with_blank_line(a2a, key):
    token, _ = key
    parts = [{"text": "first"}, {"kind": "text", "text": "second"}]
    resp = _send(a2a, token, _message(parts, metadata={"skill": "code-fix"}))
    assert resp.status_code == 200
    assert a2a.state["launch"][0][2] == "first\n\nsecond"


def test_data_part_fenced_json(a2a, key):
    token, _ = key
    parts = [
        {"kind": "text", "text": "context"},
        {"kind": "data", "data": {"bug": "tests/test_x.py"}},
    ]
    resp = _send(a2a, token, _message(parts, metadata={"skill": "code-fix"}))
    assert resp.status_code == 200
    kickoff = a2a.state["launch"][0][2]
    assert kickoff.startswith("context")
    assert "```" in kickoff
    assert '"bug"' in kickoff and "tests/test_x.py" in kickoff


def test_empty_kickoff_invalid_params(a2a, key):
    token, _ = key
    resp = _send(a2a, token, _message([], metadata={"skill": "code-fix"}))
    assert _error(resp)["code"] == -32602
    assert a2a.state["launch"] == []


def test_kickoff_over_limit_invalid_params(a2a, home, key):
    _write_a2a_config(home, max_kickoff_bytes=16)
    token, _ = key
    resp = _send_text(a2a, token, "x" * 64, metadata={"skill": "code-fix"})
    assert _error(resp)["code"] == -32602
    assert a2a.state["launch"] == []


def test_task_id_rejected(a2a, key):
    # A taskId now continues an existing task. This fixture has no store entry
    # for "run-1", so the continuation is answered TaskNotFound — never a launch.
    token, _ = key
    resp = _send_text(a2a, token, task_id="run-1", metadata={"skill": "code-fix"})
    err = _error(resp)
    assert err["code"] == -32001
    assert a2a.state["launch"] == []


def test_skill_metadata_precedence(a2a, key):
    token, _ = key
    _send_text(a2a, token, metadata={"skill": "code-fix"},
               msg_metadata={"skill": "framework-edit"})
    assert a2a.state["launch"][0][1] == "code-fix"
    _send_text(a2a, token, msg_metadata={"skill": "code-fix"})
    assert a2a.state["launch"][1][1] == "code-fix"


def test_single_skill_used_without_metadata(a2a, key):
    token, _ = key
    resp = _send_text(a2a, token)
    assert resp.status_code == 200
    assert a2a.state["launch"][0][1] == "code-fix"


def test_two_skills_without_metadata_invalid(a2a, home, key):
    _write_a2a_config(home, skills=["code-fix", "bug-audit-cmgk"])
    token, _ = key
    assert _error(_send_text(a2a, token))["code"] == -32602
    assert a2a.state["launch"] == []


def test_skill_not_in_config_invalid(a2a, key):
    token, _ = key
    assert _error(_send_text(a2a, token, metadata={"skill": "framework-edit"}))["code"] == -32602
    assert a2a.state["launch"] == []


def test_launch_failure_internal_error(a2a, monkeypatch, key):
    token, _ = key
    monkeypatch.setattr(
        a2a.routes, "_launch",
        lambda h, recipe, kickoff: {"ok": False, "error": "kickoff_markdown required"},
    )
    err = _error(_send_text(a2a, token, metadata={"skill": "code-fix"}))
    assert err["code"] == -32603
    assert "kickoff_markdown required" in err["message"]


def test_post_accepts_a2a_json_content_type(a2a, key):
    token, _ = key
    resp = a2a.client.post(
        "/a2a",
        content=json.dumps(_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"}))),
        headers={**_auth(token), "Content-Type": "application/a2a+json"},
    )
    assert resp.status_code == 200
    assert resp.json()["result"]["task"]["status"]["state"] == "TASK_STATE_SUBMITTED"


# ── GetTask state mapping ────────────────────────────────────────────────────

_NEEDS_ANSWERS = {
    "profile_status": "needs_answers",
    "profile_questions": ["Which module owns the bug?", "Which test covers it?"],
}

_V1_CASES = [
    pytest.param(None, None, False, "TASK_STATE_SUBMITTED", id="no-row"),
    pytest.param("executing", None, False, "TASK_STATE_WORKING", id="live"),
    pytest.param("published", None, False, "TASK_STATE_COMPLETED", id="published"),
    pytest.param("failed", _NEEDS_ANSWERS, False, "TASK_STATE_INPUT_REQUIRED", id="needs-answers"),
    pytest.param("failed", None, True, "TASK_STATE_CANCELED", id="cancel-requested"),
    pytest.param("failed", None, False, "TASK_STATE_FAILED", id="failed"),
    pytest.param("rolled_back", None, False, "TASK_STATE_FAILED", id="rolled-back"),
    pytest.param("not_needed", None, False, "TASK_STATE_CANCELED", id="not-needed"),
    pytest.param("superseded", None, False, "TASK_STATE_CANCELED", id="superseded"),
]


@pytest.mark.parametrize(
    ("row_status", "profile", "cancel_requested", "expected"),
    _V1_CASES,
)
def test_gettask_v1_state_mapping(a2a, home, key, row_status, profile,
                                  cancel_requested, expected):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    if row_status is not None:
        a2a.state["rows"][rid] = _row(rid, row_status)
    if profile is not None:
        _write_profile(home, rid, profile)
    if cancel_requested:
        store = _read_store(home)
        store[rid]["cancel_requested"] = True
        _write_store(home, store)
    fetched = _send(a2a, token, {"id": rid}, method="GetTask").json()["result"]
    assert fetched["status"]["state"] == expected


def test_input_required_carries_questions(a2a, home, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    a2a.state["rows"][rid] = _row(rid, "failed")
    _write_profile(home, rid, _NEEDS_ANSWERS)
    fetched = _send(a2a, token, {"id": rid}, method="GetTask").json()["result"]
    assert fetched["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    rendered = json.dumps(fetched["status"]["message"])
    for question in _NEEDS_ANSWERS["profile_questions"]:
        assert question in rendered


def test_published_carries_run_summary_artifact(a2a, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    row = _row(rid, "published")
    a2a.state["rows"][rid] = row
    fetched = _send(a2a, token, {"id": rid}, method="GetTask").json()["result"]
    assert fetched["status"]["state"] == "TASK_STATE_COMPLETED"
    artifact = fetched["artifacts"][0]
    assert artifact["artifactId"] == "run-summary"
    assert artifact["name"] == "run-summary"
    data_part, text_part = artifact["parts"]
    assert data_part["data"] == {
        "run_id": rid, "recipe": "code-fix", "status": "published",
        "verdict": row["verdict"], "cost_usd": row["cost_usd"],
        "duration_ms": row["duration_ms"], "artifact_hash": row["artifact_hash"],
    }
    assert data_part["mediaType"] == "application/json"
    assert text_part["mediaType"] == "text/plain"
    assert text_part["text"].strip()
    assert "\n" not in text_part["text"]
    for part in artifact["parts"]:
        assert "kind" not in part
        assert "/" not in json.dumps(part.get("data", part.get("text", "")))


def test_v03_lowercase_states_and_kinds(a2a, home, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    a2a.state["rows"][rid] = _row(rid, "published")
    result = _send(a2a, token, {"id": rid}, method="tasks/get").json()["result"]
    assert result["kind"] == "task"
    assert result["status"]["state"] == "completed"
    assert {p["kind"] for p in result["artifacts"][0]["parts"]} == {"data", "text"}

    a2a.state["rows"][rid] = _row(rid, "failed")
    _write_profile(home, rid, _NEEDS_ANSWERS)
    result = _send(a2a, token, {"id": rid}, method="tasks/get").json()["result"]
    assert result["status"]["state"] == "input-required"
    assert result["status"]["message"]["role"] == "agent"


# ── ownership ────────────────────────────────────────────────────────────────


def test_unknown_id_task_not_found(a2a, key):
    token, _ = key
    assert _error(_send(a2a, token, {"id": "run-does-not-exist"}, method="GetTask"))["code"] == -32001


def test_other_key_task_not_found(a2a, home, key):
    token, _ = key
    other, _ = _mint(home, ["recipe:code-fix"])
    rid = _submitted(a2a, token)["id"]
    assert _send(a2a, token, {"id": rid}, method="GetTask").status_code == 200
    denied = _send(a2a, other, {"id": rid}, method="GetTask")
    assert _error(denied)["code"] == -32001
    missing = _send(a2a, other, {"id": "run-does-not-exist"}, method="GetTask")
    assert _error(missing)["code"] == -32001


# ── CancelTask ───────────────────────────────────────────────────────────────


def test_cancel_live_run_stops_and_flags(a2a, home, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    a2a.state["rows"][rid] = _row(rid, "executing")
    resp = _send(a2a, token, {"id": rid}, method="CancelTask")
    assert resp.status_code == 200
    assert resp.json()["result"]["status"]["state"] == "TASK_STATE_WORKING"
    assert a2a.state["stop"] == [(home, rid)]
    assert _read_store(home)[rid]["cancel_requested"] is True
    a2a.state["rows"][rid] = _row(rid, "failed")
    fetched = _send(a2a, token, {"id": rid}, method="GetTask").json()["result"]
    assert fetched["status"]["state"] == "TASK_STATE_CANCELED"


def test_cancel_terminal_run_not_cancelable(a2a, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    a2a.state["rows"][rid] = _row(rid, "published")
    assert _error(_send(a2a, token, {"id": rid}, method="CancelTask"))["code"] == -32002
    assert a2a.state["stop"] == []


# ── JSON-RPC error codes ─────────────────────────────────────────────────────


def test_file_part_content_type_error(a2a, key):
    token, _ = key
    parts = [{"kind": "file", "file": {"bytes": "AAAA", "mimeType": "application/octet-stream"}}]
    resp = _send(a2a, token, _message(parts, metadata={"skill": "code-fix"}))
    assert _error(resp)["code"] == -32005


def test_send_streaming_returns_event_stream(a2a, key, monkeypatch):
    # Streaming is supported now: SendStreamingMessage answers text/event-stream.
    # The row script goes none -> published so the stream terminates at once,
    # and the sleep seam is neutralised so the test never waits a poll interval.
    token, _ = key
    rows = iter([None, _row("run-1", "published")])
    monkeypatch.setattr(
        a2a.routes, "_run_row", lambda h, rid: next(rows, _row(rid, "published"))
    )
    monkeypatch.setattr(a2a.routes, "_sleep", lambda seconds: None)
    resp = _send_text(a2a, token, method="SendStreamingMessage",
                      metadata={"skill": "code-fix"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert any(line.startswith("data:") for line in resp.text.splitlines())
    assert "TASK_STATE_COMPLETED" in resp.text


def test_unknown_method_error(a2a, key):
    token, _ = key
    assert _error(_send(a2a, token, {}, method="ListTasks"))["code"] == -32601


def test_malformed_json_parse_error(a2a, key):
    token, _ = key
    resp = a2a.client.post(
        "/a2a", content="{not json",
        headers={**_auth(token), "Content-Type": "application/json"},
    )
    assert _error(resp)["code"] == -32700


def test_version_header_error(a2a, key):
    token, _ = key
    resp = a2a.client.post(
        "/a2a",
        json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        headers={**_auth(token), "A2A-Version": "9.9"},
    )
    assert _error(resp)["code"] == -32009
    assert a2a.state["launch"] == []


# ── tiers ────────────────────────────────────────────────────────────────────


def test_simple_tier_remote_caller_403(a2a, key):
    a2a.state["local"] = False
    assert a2a.client.get("/.well-known/agent-card.json").status_code == 403
    token, _ = key
    post = _send_text(a2a, token, metadata={"skill": "code-fix"})
    assert post.status_code == 403


def test_secure_tier_http_public_url_503(a2a, home):
    _write_a2a_config(home, tier="secure", public_url="http://a2a.example.test")
    assert a2a.client.get("/.well-known/agent-card.json").status_code == 503


def test_secure_tier_with_simple_keys_503(a2a, home):
    _write_a2a_config(home, tier="secure", public_url="https://a2a.example.test")
    card = a2a.client.get("/.well-known/agent-card.json")
    assert card.status_code == 503
    assert "secure A2A needs secure-tier API keys" in card.json()["error"]


def test_secure_tier_https_advertises_public_url(a2a, home, monkeypatch):
    monkeypatch.setattr(apikeys, "_vault_env", lambda: _FakeVaultEnv())
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "apikeys.yaml").write_text("tier: secure\n", encoding="utf-8")
    apikeys.create_key(home, label="secure", scopes=["recipe:code-fix"])
    public_url = "https://a2a.example.test"
    _write_a2a_config(home, tier="secure", public_url=public_url)
    card = a2a.client.get("/.well-known/agent-card.json")
    assert card.status_code == 200, card.text
    body = card.json()
    assert body["url"] == public_url
    assert body["supportedInterfaces"][0]["url"].startswith(public_url)
    assert body["supportedInterfaces"][0]["url"].endswith("/a2a")


# ── home resolution ──────────────────────────────────────────────────────────


def _decoy_home(tmp_path: Path) -> Path:
    decoy = tmp_path / "decoy"
    (decoy / "config").mkdir(parents=True)
    (decoy / "state.db").touch()
    (decoy / "config" / "a2a.yaml").write_text("enabled: false\n", encoding="utf-8")
    return decoy


def test_home_header_ignored(a2a, home, tmp_path, key):
    decoy = _decoy_home(tmp_path)
    token, _ = key
    card = a2a.client.get(
        "/.well-known/agent-card.json", headers={"X-Mini-Ork-Home": str(decoy)}
    )
    assert card.status_code == 200
    assert card.json()["skills"][0]["id"] == "code-fix"
    resp = a2a.client.post(
        "/a2a", json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        headers={**_auth(token), "X-Mini-Ork-Home": str(decoy)},
    )
    assert resp.status_code == 200
    assert a2a.state["launch"][0][0] == home
    assert (home / "a2a" / "tasks.json").exists()
    assert not (decoy / "a2a" / "tasks.json").exists()


def test_home_query_param_ignored(a2a, home, tmp_path, key):
    decoy = _decoy_home(tmp_path)
    token, _ = key
    card = a2a.client.get(
        "/.well-known/agent-card.json", params={"home": str(decoy)}
    )
    assert card.status_code == 200
    resp = a2a.client.post(
        "/a2a", json=_rpc("SendMessage", _text_params(metadata={"skill": "code-fix"})),
        params={"home": str(decoy)}, headers=_auth(token),
    )
    assert resp.status_code == 200
    assert a2a.state["launch"][0][0] == home


# ── task store ───────────────────────────────────────────────────────────────


def test_store_shape_and_mode(a2a, home, key):
    token, record = key
    rid = _submitted(a2a, token)["id"]
    path = _store_path(home)
    assert path.exists()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    entry = _read_store(home)[rid]
    assert entry["key_id"] == record["key_id"]
    assert entry["skill"] == "code-fix"
    assert entry["context_id"] == rid
    assert entry["created_at"]
    assert entry["cancel_requested"] is False


def test_context_id_from_message(a2a, home, key):
    token, _ = key
    task = _submitted(a2a, token, context_id="ctx-42")
    assert task["contextId"] == "ctx-42"
    assert _read_store(home)[task["id"]]["context_id"] == "ctx-42"


def test_corrupt_store_degrades_to_not_found(a2a, home, key):
    token, _ = key
    rid = _submitted(a2a, token)["id"]
    _store_path(home).write_text("{not json", encoding="utf-8")
    resp = _send(a2a, token, {"id": rid}, method="GetTask")
    assert _error(resp)["code"] == -32001
