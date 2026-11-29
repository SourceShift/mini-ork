"""Unit tests for team mode: roles on API keys, the RBAC middleware, audit.

Covers every Done When clause of the team-mode kickoff. Each app is built with
the real ``create_app`` factory plus a couple of probe routes so middleware
state (``request.state.mo_principal``) and the ``require_token`` bridge are
observable without touching the production routes.
"""
from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
import yaml
from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.testclient import TestClient

from mini_ork import apikeys
from mini_ork.web.app import create_app
from mini_ork.web.auth import require_token


# ── helpers ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


def write_team(home: Path, **overrides) -> None:
    config = {"enabled": True, "tier": "simple", "audit": True}
    config.update(overrides)
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "team.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
    )


def mint(home: Path, role, label: str) -> tuple[str, str]:
    token, record = apikeys.create_key(
        home, label=label, scopes=["recipe:code-fix"], role=role
    )
    return token, record["key_id"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def make_app(home: Path) -> FastAPI:
    app = create_app(home=home, dev_cors=False)

    @app.get("/__probe")
    def probe_get(request: Request) -> dict:
        return {"principal": getattr(request.state, "mo_principal", None)}

    @app.post("/__probe")
    def probe_post(request: Request) -> dict:
        return {"principal": getattr(request.state, "mo_principal", None)}

    @app.post("/__token")
    def token_probe(label: str = Depends(require_token)) -> dict:
        return {"label": label}

    @app.post("/__boom")
    def boom_probe() -> dict:
        raise RuntimeError("route blew up")

    @app.websocket("/__ws")
    async def probe_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close()

    return app


def client_for(home: Path) -> TestClient:
    return TestClient(make_app(home), raise_server_exceptions=False)


def ws_connects(client: TestClient, path: str, token: str) -> bool:
    try:
        with client.websocket_connect(path, headers=auth(token)) as websocket:
            return websocket.receive_json() == {"ok": True}
    except Exception:
        return False


def audit_lines(home: Path) -> list[str]:
    path = home / "audit" / "team-access.jsonl"
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


# ── team mode off ────────────────────────────────────────────────────────────


def test_off_is_byte_identical_and_token_file_still_enforced(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    client = client_for(home)  # no config/team.yaml

    assert client.get("/api/v1/features").status_code == 200
    assert client.post("/__token").status_code == 401
    assert not (home / "audit").exists()


def test_enabled_false_is_a_no_op(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home, enabled=False)
    client = client_for(home)

    assert client.get("/api/v1/features").status_code == 200
    assert client.post("/__token").status_code == 401


# ── 401 / 403 / principal ────────────────────────────────────────────────────


def test_missing_credential_is_401_with_www_authenticate(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    response = client_for(home).get("/api/v1/features")

    assert response.status_code == 401
    assert "bearer" in response.headers.get("www-authenticate", "").lower()


def test_viewer_reads_and_principal_is_exposed(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, key_id = mint(home, "viewer", "vera")
    client = client_for(home)

    response = client.get("/__probe", headers=auth(token))
    assert response.status_code == 200
    assert response.json()["principal"] == {
        "key_id": key_id,
        "label": "vera",
        "role": "viewer",
    }
    assert client.get("/api/v1/features", headers=auth(token)).status_code == 200


def test_viewer_write_is_403_naming_the_required_role(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, _ = mint(home, "viewer", "vera")

    response = client_for(home).post("/__probe", headers=auth(token))
    assert response.status_code == 403
    assert "operator" in response.text.lower()


def test_operator_write_passes_rbac(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, key_id = mint(home, "operator", "otto")

    response = client_for(home).post("/__probe", headers=auth(token))
    assert response.status_code == 200
    assert response.json()["principal"]["key_id"] == key_id
    assert response.json()["principal"]["role"] == "operator"


# ── admin-gated surfaces ─────────────────────────────────────────────────────


def test_pty_requires_admin(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    operator, _ = mint(home, "operator", "otto")
    admin, _ = mint(home, "admin", "ada")
    client = client_for(home)

    denied = client.get("/api/v1/pty", headers=auth(operator))
    assert denied.status_code == 403
    assert "admin" in denied.text.lower()
    assert client.get("/api/v1/pty", headers=auth(admin)).status_code != 403


def test_websocket_requires_admin(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    operator, _ = mint(home, "operator", "otto")
    admin, _ = mint(home, "admin", "ada")
    client = client_for(home)

    assert ws_connects(client, "/__ws", operator) is False
    assert ws_connects(client, "/__ws", admin) is True


# ── exempt surfaces ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/health", "/alive"])
def test_liveness_is_exempt(
    home: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    assert client_for(home).get(path).status_code == 200


@pytest.mark.parametrize("path", ["/ready", "/.well-known/agent-card.json"])
def test_readiness_and_agent_card_are_not_rbac_blocked(
    home: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    assert client_for(home).get(path).status_code != 401


def test_intake_webhook_is_exempt(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MO_INTAKE_WEBHOOKS", raising=False)
    write_team(home)
    response = client_for(home).post("/api/v1/intake/github", json={})
    assert response.status_code != 401


def test_a2a_is_exempt(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    response = client_for(home).post(
        "/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "message/send"}
    )
    assert response.status_code != 401


# ── revoked / roleless credentials ──────────────────────────────────────────


def test_revoked_roleless_and_cleared_keys_are_401(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)

    revoked_token, revoked_id = mint(home, "viewer", "rev")
    apikeys.revoke_key(home, revoked_id)
    roleless_token, _ = mint(home, None, "norole")
    demoted_token, demoted_id = mint(home, "viewer", "demoted")
    apikeys.set_role(home, demoted_id, None)

    client = client_for(home)
    for token in (revoked_token, roleless_token, demoted_token):
        response = client.get("/__probe", headers=auth(token))
        assert response.status_code == 401
        assert "bearer" in response.headers.get("www-authenticate", "").lower()


# ── fail-closed configuration ───────────────────────────────────────────────


def test_secure_tier_with_simple_keys_is_503(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    mint(home, "admin", "ada")  # default API-key tier is simple
    write_team(home, tier="secure")

    response = client_for(home).get("/api/v1/features")
    assert response.status_code == 503
    assert "secure-tier API keys" in response.text


@pytest.mark.parametrize("overrides", [{"mystery_key": True}, {"tier": "enterprise"}])
def test_bad_team_config_is_503_on_every_request(
    home: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home, **overrides)
    client = client_for(home)

    for path in ("/api/v1/features", "/health"):
        response = client.get(path)
        assert response.status_code == 503
        assert "error" in response.json()


# ── audit ────────────────────────────────────────────────────────────────────


def test_audit_one_0600_line_without_secrets(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, key_id = mint(home, "operator", "otto")

    response = client_for(home).post(
        "/__probe?secret=QUERYTOKEN",
        headers=auth(token),
        json={"password": "BODYSECRET"},
    )
    assert response.status_code == 200

    audit_path = home / "audit" / "team-access.jsonl"
    assert audit_path.is_file()
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600

    lines = audit_lines(home)
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert isinstance(entry.get("at"), str) and entry["at"]
    assert entry["key_id"] == key_id
    assert entry["label"] == "otto"
    assert entry["role"] == "operator"
    assert entry["method"] == "POST"
    assert entry["path"] == "/__probe"
    assert entry["status"] == 200
    assert token not in lines[0]
    assert "QUERYTOKEN" not in lines[0]
    assert "BODYSECRET" not in lines[0]


def test_audit_logs_denied_writes_and_skips_reads(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    viewer_token, viewer_id = mint(home, "viewer", "vera")
    client = client_for(home)

    assert client.get("/__probe", headers=auth(viewer_token)).status_code == 200
    assert audit_lines(home) == []

    assert client.post("/__probe", headers=auth(viewer_token)).status_code == 403
    assert client.post("/__probe").status_code == 401

    entries = [json.loads(line) for line in audit_lines(home)]
    assert [e["status"] for e in entries] == [403, 401]
    assert entries[0]["key_id"] == viewer_id
    assert entries[1]["key_id"] is None


def test_audit_records_a_route_that_raised_as_500(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that reached a route and crashed is still attributable."""
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, key_id = mint(home, "operator", "otto")

    assert client_for(home).post("/__boom", headers=auth(token)).status_code == 500
    entries = [json.loads(line) for line in audit_lines(home)]
    assert len(entries) == 1
    assert entries[0]["key_id"] == key_id
    assert entries[0]["path"] == "/__boom"
    assert entries[0]["status"] == 500


# ── role-only keys ──────────────────────────────────────────────────────────


def test_role_only_key_mints_and_authorizes(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kickoff item 3: a key may be role-only; scopes and a role are optional."""
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, record = apikeys.create_key(home, label="ada", scopes=[], role="admin")

    assert record["role"] == "admin"
    assert record["scopes"] == []
    assert client_for(home).get("/__probe", headers=auth(token)).status_code == 200


def test_key_without_scope_or_role_is_still_rejected(home: Path) -> None:
    with pytest.raises(ValueError, match="at least one scope"):
        apikeys.create_key(home, label="nothing", scopes=[])


def test_cli_create_role_only_key_exits_zero(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from mini_ork.cli import apikeys_cmd

    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    assert apikeys_cmd.main(["create", "--label", "ada", "--role", "admin"]) == 0
    token = capsys.readouterr().out.strip()
    assert token.startswith("mok_")
    assert [r["role"] for r in apikeys.list_keys(home)] == ["admin"]


# ── CORS wraps RBAC ─────────────────────────────────────────────────────────


def test_rbac_denial_carries_cors_headers(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cross-origin browser must be able to read the 401, not just see a CORS error."""
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)

    response = TestClient(
        create_app(home=home, dev_cors=True), raise_server_exceptions=False
    ).get("/api/v1/features", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 401
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"


# ── require_token bridge ────────────────────────────────────────────────────


def test_require_token_accepts_operator_principal_without_token_file(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    token, _ = mint(home, "operator", "otto")
    assert not (home / "auth-tokens.txt").exists()

    response = client_for(home).post("/__token", headers=auth(token))
    assert response.status_code == 200
    assert response.json()["label"] == "otto"


def test_require_token_rejects_a_viewer_principal(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException
    from starlette.requests import Request as StarletteRequest

    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    request = StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "headers": [],
            "state": {
                "mo_principal": {
                    "key_id": "0123456789ab",
                    "label": "vera",
                    "role": "viewer",
                }
            },
        }
    )
    with pytest.raises(HTTPException) as excinfo:
        require_token(request)
    assert excinfo.value.status_code == 401


# ── home resolution ─────────────────────────────────────────────────────────


def test_home_header_cannot_redirect_authorization(
    home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    write_team(home)
    server_token, _ = mint(home, "viewer", "local")

    other = tmp_path / "other-home"
    other.mkdir()
    foreign_token, _ = mint(other, "admin", "intruder")
    client = client_for(home)

    allowed = client.get(
        "/__probe",
        headers={**auth(server_token), "X-Mini-Ork-Home": str(other)},
    )
    assert allowed.status_code == 200

    denied = client.get(
        "/__probe",
        headers={**auth(foreign_token), "X-Mini-Ork-Home": str(other)},
    )
    assert denied.status_code == 401
