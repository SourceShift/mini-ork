"""Role-based team access for ``mini-ork serve``.

``mini-ork serve`` started life as a single-operator server: write endpoints
trusted one plaintext ``auth-tokens.txt``. A team needs identities and roles —
who may watch, who may start and stop runs, who administers — and every request
must be attributable. This module adds that layer on top of the existing scoped
API keys (:mod:`mini_ork.apikeys`), whose records now carry an optional
``role``.

**Off by default.** ``<home>/config/team.yaml`` chooses:

```yaml
enabled: true
tier: simple      # simple | secure
audit: true       # default
```

A missing file, or ``enabled: false``, makes :class:`TeamRBACMiddleware` a
no-op — behaviour is byte-identical to the single-operator server. An unknown
key, an unknown tier, or (in the ``secure`` tier) an API-key store that is not
``secure`` is a configuration error that answers every request with 503: this
layer fails closed, never open.

**Who needs what** (team mode on):

==============================================  ==================
request                                          requires
==============================================  ==================
``/.well-known/*``, ``/a2a``, ``/health``,       exempt (they do
``/alive``, ``/ready``, ``/api/v1/intake/*``,    their own auth)
``/api/v1/chat/*``
``/api/v1/pty`` and every WebSocket route        ``admin``
any other GET or HEAD                            ``viewer``
POST, PUT, PATCH, DELETE                         ``operator``
==============================================  ==================

``OPTIONS`` is exempt so a browser CORS preflight (which never carries the
credential) still reaches :class:`CORSMiddleware`; the credentialed request
that follows is enforced normally.

The middleware is pure ASGI, not ``BaseHTTPMiddleware``, because the latter
never sees a ``websocket`` scope — ``/api/v1/pty`` and ``/sockets/*`` would
otherwise bypass the adapter entirely.

The home is resolved with :func:`mini_ork.web.deps.get_default_home` only. The
``X-Mini-Ork-Home`` header and ``home`` query parameter select a *workspace*;
they must never influence authorization.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import apikeys
from .deps import get_default_home

__all__ = [
    "ROLE_ORDER",
    "TeamConfigError",
    "TeamRBACMiddleware",
    "load_team_config",
    "role_at_least",
]

TEAM_CONFIG_RELPATH = Path("config") / "team.yaml"
AUDIT_RELPATH = Path("audit") / "team-access.jsonl"

ROLE_ORDER = {"viewer": 0, "operator": 1, "admin": 2}

_CONFIG_KEYS = frozenset({"enabled", "tier", "audit"})
_TIERS = ("simple", "secure")
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_UNAUDITED_METHODS = _SAFE_METHODS | {"OPTIONS"}

_EXEMPT_EXACT = frozenset({"/health", "/alive", "/ready", "/a2a"})
# Router prefixes that carry their own auth: the bare path and its children.
_EXEMPT_TREE = ("/.well-known", "/a2a", "/api/v1/intake", "/api/v1/chat")

_PTY_PREFIX = "/api/v1/pty"


class TeamConfigError(Exception):
    """A ``team.yaml`` (or tier) problem. Fail closed; never fail open."""


def role_at_least(role: str | None, required: str) -> bool:
    """Whether ``role`` is at least ``required`` in ``viewer < operator < admin``."""
    if role is None:
        return False
    return ROLE_ORDER.get(role, -1) >= ROLE_ORDER[required]


def load_team_config(home: Path) -> dict | None:
    """Parse ``<home>/config/team.yaml``.

    Returns ``None`` when team mode is off (a missing file or
    ``enabled: false``). Otherwise a validated dict with ``enabled``, ``tier``
    and ``audit``. Any structural problem raises :class:`TeamConfigError`.
    """
    path = Path(home) / TEAM_CONFIG_RELPATH
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TeamConfigError(
            f"could not read {path}: {exc.strerror or exc}"
        ) from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise TeamConfigError(f"{path} is not valid YAML") from None
    if not isinstance(data, dict):
        raise TeamConfigError(
            f"{path} must be a mapping with 'enabled', 'tier' and 'audit'"
        )
    unknown = set(data) - _CONFIG_KEYS
    if unknown:
        raise TeamConfigError(
            f"{path} sets unknown key(s): {', '.join(sorted(unknown))}"
        )
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise TeamConfigError(f"{path} 'enabled' must be true or false")
    if not enabled:
        return None
    tier = data.get("tier", "simple")
    if tier not in _TIERS:
        raise TeamConfigError(
            f"{path} sets unknown tier {tier!r}; use 'simple' or 'secure'"
        )
    audit = data.get("audit", True)
    if not isinstance(audit, bool):
        raise TeamConfigError(f"{path} 'audit' must be true or false")
    return {"enabled": True, "tier": tier, "audit": audit}


def _is_exempt(path: str) -> bool:
    if path in _EXEMPT_EXACT:
        return True
    return any(path == tree or path.startswith(tree + "/") for tree in _EXEMPT_TREE)


def _requires_admin(path: str) -> bool:
    return path == _PTY_PREFIX or path.startswith(_PTY_PREFIX + "/")


def _required_role(scope_type: str, path: str, method: str) -> str:
    if scope_type == "websocket":
        return "admin"
    if _requires_admin(path):
        return "admin"
    if method in _SAFE_METHODS:
        return "viewer"
    return "operator"


def _audit_path(home: Path) -> Path:
    return Path(home) / AUDIT_RELPATH


def append_audit(
    home: Path,
    *,
    principal: dict | None,
    method: str,
    path: str,
    status: int,
) -> None:
    """Append one JSON line to ``<home>/audit/team-access.jsonl`` at mode 0600.

    The line carries who/where/outcome only: ``at``, ``key_id``, ``label``,
    ``role``, ``method``, ``path``, ``status``. There is no token, no query
    string and no body — the caller passes the bare path, never ``?query``.
    """
    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "key_id": (principal or {}).get("key_id"),
        "label": (principal or {}).get("label"),
        "role": (principal or {}).get("role"),
        "method": method.upper(),
        "path": path,
        "status": status,
    }
    target = _audit_path(home)
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        # os.open's mode is masked by the process umask; enforce 0600 explicitly.
        os.chmod(target, 0o600)
    except OSError as exc:
        # An audit write must never be silent: say so, then let the request
        # finish (the access decision itself already happened).
        sys.stderr.write(f"mini-ork rbac: could not write {target}: {exc}\n")


class TeamRBACMiddleware:
    """Pure-ASGI role enforcement for HTTP and WebSocket scopes.

    One ``add_middleware`` registration in :func:`mini_ork.web.app.create_app`
    is the whole wiring. With team mode off every request — and every
    WebSocket — passes straight through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        home = get_default_home()
        try:
            config = load_team_config(home)
            if config is not None and config["tier"] == "secure":
                if apikeys.load_tier(home) != "secure":
                    raise TeamConfigError(
                        "team secure tier needs secure-tier API keys"
                    )
        except (TeamConfigError, apikeys.ApiKeyConfigError) as exc:
            await self._fail_closed(scope, receive, send, str(exc))
            return

        if config is None:
            await self.app(scope, receive, send)
            return

        audit = bool(config.get("audit", True))
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path") or "/")

        if scope_type == "http" and method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        exempt = scope_type == "http" and _is_exempt(path)
        principal: dict | None = None

        if not exempt:
            token = apikeys.bearer_token(Headers(scope=scope).get("authorization"))
            try:
                check = apikeys.verify_key(home, token) if token else None
            except apikeys.ApiKeyConfigError as exc:
                await self._fail_closed(scope, receive, send, str(exc))
                return

            if check is not None and check.ok and check.role is not None:
                principal = {
                    "key_id": check.key_id,
                    "label": check.label,
                    "role": check.role,
                }
            if principal is None:
                await self._deny(
                    scope, receive, send,
                    status=401,
                    body={"error": "unauthorized"},
                    headers={"WWW-Authenticate": 'Bearer realm="mini-ork"'},
                    home=home,
                    audit=audit,
                    principal=None,
                )
                return

            required = _required_role(scope_type, path, method)
            if not role_at_least(principal["role"], required):
                await self._deny(
                    scope, receive, send,
                    status=403,
                    body={"error": f"requires {required}"},
                    headers=None,
                    home=home,
                    audit=audit,
                    principal=principal,
                )
                return

        if principal is not None:
            # Starlette's Request.state reads scope["state"]; setting it here is
            # what makes request.state.mo_principal visible to the route.
            scope.setdefault("state", {})["mo_principal"] = principal

        if scope_type == "http" and method not in _UNAUDITED_METHODS:
            await self._call_with_audit(
                scope, receive, send,
                home=home,
                audit=audit,
                principal=principal,
            )
            return

        await self.app(scope, receive, send)

    async def _call_with_audit(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        home: Path,
        audit: bool,
        principal: dict | None,
    ) -> None:
        status = {"code": 500}

        async def send_wrapper(message) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Write the audit line even when the route raised: a write that
            # reached a route and crashed with 500 (possibly after a partial
            # side effect) must still be attributable. ``status`` stays at its
            # 500 default when no response start ever reached the client.
            if audit:
                append_audit(
                    home,
                    principal=principal,
                    method=str(scope.get("method", "")),
                    path=str(scope.get("path") or "/"),
                    status=status["code"],
                )

    async def _deny(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        status: int,
        body: dict,
        headers: dict | None,
        home: Path,
        audit: bool,
        principal: dict | None,
    ) -> None:
        if scope.get("type") == "websocket":
            # A WebSocket has no status line; 1008 (policy violation) is the
            # closest equivalent to a 401/403 and the client sees a failed
            # handshake rather than an open socket.
            await send(
                {
                    "type": "websocket.close",
                    "code": 1008,
                    "reason": str(body.get("error", "denied")),
                }
            )
            return
        if audit:
            append_audit(
                home,
                principal=principal,
                method=str(scope.get("method", "")),
                path=str(scope.get("path") or "/"),
                status=status,
            )
        await JSONResponse(body, status_code=status, headers=headers)(
            scope, receive, send
        )

    async def _fail_closed(
        self, scope: Scope, receive: Receive, send: Send, message: str
    ) -> None:
        if scope.get("type") == "websocket":
            await send(
                {"type": "websocket.close", "code": 1011, "reason": "team config error"}
            )
            return
        await JSONResponse({"error": message}, status_code=503)(scope, receive, send)
