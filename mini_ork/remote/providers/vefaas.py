"""BytePlus veFaaS node provider: one AIO cloud sandbox per run (or per node).

``provider: vefaas`` in an environment profile makes ``--placement remote``
create a veFaaS Cloud Sandbox (BytePlus Function Service running the
``all-in-one-sandbox`` image) for the run, boot the node-agent inside it, and
reach it through the Sandbox App's unified access domain. The boot sequence is
shared by every sandbox cloud (:mod:`mini_ork.remote.providers.sandbox_node`);
this module is only the veFaaS adapter.

veFaaS specifics:

* the control plane is the veFaaS OpenAPI (``POST
  https://vefaas.<region>.byteplusapi.com/?Action=<Action>&Version=2024-06-06``),
  signed with BytePlus SigV4. There is no SDK — this module speaks it with the
  standard library. The signer is ported from deer-flow's
  ``community/vefaas_sandbox/client.py`` (MIT, commit
  ``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``); see ``THIRD_PARTY.md``.
* the data plane is the instance's AIO HTTP API on the Sandbox App's access
  domain, routed by header ``X-Faas-Instance-Name: <SandboxId>`` (or a
  ``{sandbox_id}`` placeholder in the base URL). The node-agent (loopback
  ``127.0.0.1:7091``) is reached through the AIO port proxy ``/proxy/7091/``.
  That last hop is documented by AIO but not verified end to end on veFaaS, so
  the provider is marked experimental in its ``kind`` and its docs.
* idempotency key: the ``mo.*`` labels as metadata (``mo.run`` / ``mo.node``) —
  veFaaS generates the sandbox id, so there is no name to key on, exactly like
  E2B.
* exec returns a non-zero exit (does not raise); ``status == "timed_out"`` maps
  to 124. Background processes hang unless stdin/stdout/stderr are redirected.

Connection settings (``BYTEPLUS_VEFAAS_SANDBOX_APP_ID``,
``BYTEPLUS_VEFAAS_SANDBOX_BASE_URL``, ``BYTEPLUS_REGION``,
``BYTEPLUS_VEFAAS_ENDPOINT``, ``BYTEPLUS_VEFAAS_ACCESS_HEADER``) are
environment-only — there are no inline ``provider_options`` for them — because
``create``, ``attach``, ``release`` and ``reap`` run in separate processes that
only see the environment, so a provider_option would silently apply to
``create`` alone and leave the other verbs reaching the wrong sandbox. Naming
one fails closed naming the environment variable to set instead.

Credentials (``BYTEPLUS_ACCESS_KEY_ID``, ``BYTEPLUS_SECRET_ACCESS_KEY``,
optional ``BYTEPLUS_SESSION_TOKEN`` and ``BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN``)
are read through the vault chain and fail closed.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import shlex
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from mini_ork.remote.providers.base import (
    ProviderSecretMissing,
    ProviderUnavailableError,
    register_node_provider,
    resolve_provider_secret,
)
from mini_ork.remote.providers.sandbox_node import (
    LABEL_NODE,
    LABEL_PROVIDER,
    LABEL_RUN,
    LABEL_SANDBOX,
    BootOptions,
    SandboxNodeProvider,
    memory_gib,
    node_label,
    run_labels,
    ttl_minutes_default,
)

__all__ = ["VeFaaSOptions", "VeFaaSProvider", "NAME", "sign_v4_headers"]

NAME = "vefaas"
_API_VERSION = "2024-06-06"
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
# Not-found error codes from the vendor docs. An exact-code match only — never a
# substring match on the message, so a connection error naming port 4040 (or any
# id containing "404") is not misread as a missing sandbox.
_NOT_FOUND_CODES = frozenset({
    "SandboxNotFound",
    "InstanceNotFound",
    "InvalidSandboxId.NotFound",
    "ResourceNotFound.Sandbox",
    "ResourceNotFound.Instance",
})
_TERMINAL_STATES = frozenset({"terminated", "deleted", "failed", "expired", "killed"})
_POLL_INTERVAL_S = 0.2
_API_TIMEOUT_S = 60.0
_DATA_TIMEOUT_S = 300.0
# The exec command timeout is the server-side budget; the socket must outlast it
# by a margin so a command that hits its own limit returns 124 instead of racing
# the client read.
_EXEC_TIMEOUT_MARGIN_S = 30.0
# PageNumber is an unverified vendor detail, so the pagination loop needs its own
# bound (50 pages x 100 = 5000 sandboxes, far beyond any real sweep).
_LIST_PAGE_CAP = 50


def _http(method: str, url: str, *, headers: Mapping[str, str],
          body: bytes | None, timeout: float) -> tuple[int, bytes]:
    """The single network seam: one request, ``(status, body)``. Tests fake it."""
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # urllib does not wrap a failed getresponse() (socket timeout, reset,
        # bad status line) in URLError, so catch them all here or the caller
        # sees a raw TimeoutError instead of a remote-unavailable failure. The
        # URL has no userinfo (enforced in _require_https), so naming it is safe.
        detail = str(getattr(exc, "reason", None) or "") or str(exc) or type(exc).__name__
        raise ProviderUnavailableError(
            f"vefaas: {method} {url} unreachable: {detail}") from exc


def _strip_port(host: str) -> str:
    """``example.com:443`` → ``example.com`` (the default ports are not signed)."""
    if host.endswith(":443") or host.endswith(":80"):
        return host.rsplit(":", 1)[0]
    return host


def _query_pairs(query: Mapping[str, str] | Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    if isinstance(query, Mapping):
        return sorted((str(k), str(v)) for k, v in query.items())
    return sorted((str(k), str(v)) for k, v in query)


def sign_v4_headers(*, access_key: str, secret_key: str, region: str, method: str,
                    path: str, query: Mapping[str, str] | Iterable[tuple[str, str]],
                    headers: Mapping[str, str], body: bytes) -> str:
    """Compute the BytePlus SigV4 ``Authorization`` header value.

    Ported verbatim from deer-flow's ``community/vefaas_sandbox/client.py``
    (MIT, commit ``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``). BytePlus differs
    from AWS: the secret is used raw in the HMAC chain, with no ``"AWS4"``
    prefix. The signed headers are ``content-type``, ``content-md5`` (when
    present), ``host`` (with a ``:80``/``:443`` port stripped) and every
    ``x-*`` header, lower-cased and sorted. The optional ``X-Security-Token``
    (session token) is signed as an ``x-*`` header when the caller set it.
    """
    body_hash = hashlib.sha256(body).hexdigest()
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    signed: dict[str, str] = {"host": _strip_port(lower["host"])}
    for name in ("content-type", "content-md5"):
        if lower.get(name):
            signed[name] = lower[name]
    for name in sorted(lower):
        if name.startswith("x-"):
            signed[name] = lower[name]
    names = sorted(signed)
    canonical_headers = "".join(f"{n}:{signed[n]}\n" for n in names)
    signed_headers = ";".join(names)
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in _query_pairs(query))
    canonical_request = "\n".join(
        [method, path, canonical_query, canonical_headers, signed_headers, body_hash])
    x_date = lower["x-date"]
    scope = f"{x_date[:8]}/{region}/vefaas/request"
    string_to_sign = "\n".join([
        "HMAC-SHA256", x_date, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()])
    key = hmac.new(secret_key.encode("utf-8"), x_date[:8].encode("utf-8"),
                   hashlib.sha256).digest()
    for step in (region, "vefaas", "request"):
        key = hmac.new(key, step.encode("utf-8"), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (f"HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}")


class _NotFound(Exception):
    """A not-found error code from the veFaaS API (the sandbox is already gone)."""


def _metadata(result: Mapping[str, Any]) -> dict[str, str]:
    """Describe/list metadata, whether ``Metadata`` (dict) or ``MetadataList``."""
    meta = result.get("Metadata")
    if isinstance(meta, Mapping):
        return {str(k): str(v) for k, v in meta.items()}
    return {str(item.get("MetaKey")): str(item.get("MetaValue"))
            for item in (result.get("MetadataList") or [])
            if item.get("MetaKey")}


class _VeFaaSClient:
    """The veFaaS control plane: create / describe / list / kill over SigV4."""

    def __init__(self, *, access_key: str, secret_key: str, session_token: str,
                 region: str, endpoint: str, timeout: float) -> None:
        self.access_key = access_key
        self.secret_key = secret_key
        self.session_token = session_token
        self.region = region
        self.endpoint = endpoint
        self.timeout = timeout

    def _request(self, action: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        query_string = urllib.parse.urlencode({"Action": action, "Version": _API_VERSION})
        url = f"{self.endpoint.rstrip('/')}/?{query_string}"
        body = json.dumps(payload).encode("utf-8")
        parts = urllib.parse.urlsplit(url)
        headers = {
            "Host": parts.netloc,
            "X-Date": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
            "X-Content-Sha256": hashlib.sha256(body).hexdigest(),
            "Content-Type": _JSON_CONTENT_TYPE,
        }
        if self.session_token:
            headers["X-Security-Token"] = self.session_token
        headers["Authorization"] = sign_v4_headers(
            access_key=self.access_key, secret_key=self.secret_key, region=self.region,
            method="POST", path=parts.path or "/", query=urllib.parse.parse_qsl(parts.query),
            headers=headers, body=body)
        status, data = _http("POST", url, headers=headers, body=body, timeout=self.timeout)
        try:
            envelope = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            # The error envelope may not be JSON (a gateway page, a misrouted
            # proxy), so the HTTP status is all there is to name.
            raise ProviderUnavailableError(
                f"vefaas: {action} returned HTTP {status} with an unparseable body") from exc
        error = (envelope.get("ResponseMetadata") or {}).get("Error")
        code = str((error or {}).get("Code") or "")
        if code:
            # Parse the error code first whatever the status: BytePlus sends its
            # error envelope on 4xx, so a not-found reply must still reach
            # _NOT_FOUND_CODES and the code must stay in the message.
            if code in _NOT_FOUND_CODES:
                raise _NotFound(code)
            raise ProviderUnavailableError(f"vefaas: {action} failed: {code}")
        if status >= 400:
            raise ProviderUnavailableError(f"vefaas: {action} returned HTTP {status}")
        return dict(envelope.get("Result") or {})

    def create_sandbox(self, function_id: str, *, timeout_minutes: int,
                       metadata: Mapping[str, str], envs: list[dict[str, str]],
                       cpu_milli: int | None = None, memory_mb: int | None = None) -> str:
        payload: dict[str, Any] = {
            "FunctionId": function_id,
            "Timeout": timeout_minutes,
            "TimeoutUnit": "minute",
            "Metadata": dict(metadata),
            "Envs": envs,
        }
        if cpu_milli is not None:
            payload["CpuMilli"] = cpu_milli
        if memory_mb is not None:
            payload["MemoryMB"] = memory_mb
        sandbox_id = str(self._request("CreateSandbox", payload).get("SandboxId") or "").strip()
        if not sandbox_id:
            raise ProviderUnavailableError("vefaas: CreateSandbox returned no SandboxId")
        return sandbox_id

    def describe_sandbox(self, function_id: str, sandbox_id: str) -> dict[str, Any] | None:
        try:
            return self._request("DescribeSandbox", {"FunctionId": function_id,
                                                     "SandboxId": sandbox_id})
        except _NotFound:
            return None

    def list_sandboxes(self, function_id: str, *, metadata: Mapping[str, str]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        size = 100
        total: int | None = None
        while page <= _LIST_PAGE_CAP:
            result = self._request("ListSandboxes", {
                "FunctionId": function_id, "PageNumber": page, "PageSize": size,
                "Metadata": dict(metadata)})
            batch = list(result.get("Sandboxes") or result.get("Items") or [])
            if not batch:
                return items
            new_ids = 0
            for info in batch:
                sid = str(info.get("SandboxId") or info.get("Id") or "")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                new_ids += 1
                items.append(info)
            raw = result.get("Total")
            if isinstance(raw, int) and not isinstance(raw, bool):
                total = raw
            if total is not None and len(items) >= total:
                return items
            if new_ids == 0:  # PageNumber ignored: the server returned the same page again
                return items
            if len(batch) < size:
                return items
            page += 1
        return items

    def kill_sandbox(self, function_id: str, sandbox_id: str) -> None:
        try:
            self._request("KillSandbox", {"FunctionId": function_id,
                                          "SandboxId": sandbox_id})
        except _NotFound:
            return  # already gone: success


@dataclass(frozen=True)
class _Connection:
    """The connection settings, resolved from the environment for every verb."""

    function_id: str
    base_url: str
    region: str
    endpoint: str
    access_header: str
    gateway_token: str
    client: _VeFaaSClient


def _optional_secret(key: str, env: Mapping[str, str]) -> str:
    try:
        return resolve_provider_secret(key, env, provider=NAME)
    except ProviderSecretMissing:
        # Only the plain "no value anywhere" case is allowed to fall back to an
        # empty string; a broken vault backend must fail closed, not silently
        # drop the session or gateway token.
        return ""


def _require_https(url: str, variable: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise ProviderUnavailableError(
            f"vefaas: {variable} must be https:// (got scheme {parts.scheme!r})")
    if parts.username or parts.password:
        raise ProviderUnavailableError(f"vefaas: {variable} must not carry userinfo")


def _connection(env: Mapping[str, str]) -> _Connection:
    """The connection for every verb (create, list, describe, kill).

    Read from the environment only: ``create``, ``attach``, ``release`` and
    ``reap`` run in separate processes that only see ``env``, so a setting read
    from ``provider_options`` would reach ``create`` alone and leave the other
    verbs unable to re-find or delete the sandbox. The header-collision guard
    runs here, before any ``_http`` call, so every verb fails closed alike.
    """
    access_key = resolve_provider_secret("BYTEPLUS_ACCESS_KEY_ID", env, provider=NAME)
    secret_key = resolve_provider_secret("BYTEPLUS_SECRET_ACCESS_KEY", env, provider=NAME)
    session_token = _optional_secret("BYTEPLUS_SESSION_TOKEN", env)
    gateway_token = _optional_secret("BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN", env)
    function_id = (env.get("BYTEPLUS_VEFAAS_SANDBOX_APP_ID") or "").strip()
    if not function_id:
        raise ProviderUnavailableError(
            "vefaas: BYTEPLUS_VEFAAS_SANDBOX_APP_ID is required: create a Sandbox "
            "Application (all-in-one-sandbox) in the BytePlus console and export its "
            "FunctionId")
    base_url = (env.get("BYTEPLUS_VEFAAS_SANDBOX_BASE_URL") or "").strip()
    if not base_url:
        raise ProviderUnavailableError(
            "vefaas: BYTEPLUS_VEFAAS_SANDBOX_BASE_URL is required: the Sandbox App's "
            "unified access domain")
    _require_https(base_url, "BYTEPLUS_VEFAAS_SANDBOX_BASE_URL")
    region = (env.get("BYTEPLUS_REGION") or "").strip() or "ap-southeast-1"
    endpoint = (env.get("BYTEPLUS_VEFAAS_ENDPOINT") or "").strip() or \
        f"https://vefaas.{region}.byteplusapi.com"
    _require_https(endpoint, "BYTEPLUS_VEFAAS_ENDPOINT")
    access_header = (env.get("BYTEPLUS_VEFAAS_ACCESS_HEADER") or "").strip()
    if bool(access_header) != bool(gateway_token):
        raise ProviderUnavailableError(
            "vefaas: BYTEPLUS_VEFAAS_ACCESS_HEADER and "
            "BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN must be set together (gateway key "
            "auth) or both left unset")
    if access_header.lower() == "authorization" and gateway_token:
        raise ProviderUnavailableError(
            "vefaas: BYTEPLUS_VEFAAS_ACCESS_HEADER=Authorization with a gateway token "
            "would collide with the node-agent's Authorization bearer — disable key "
            "auth on the Sandbox App route, or use a different header")
    client = _VeFaaSClient(access_key=access_key, secret_key=secret_key,
                           session_token=session_token, region=region, endpoint=endpoint,
                           timeout=_API_TIMEOUT_S)
    return _Connection(function_id=function_id, base_url=base_url, region=region,
                       endpoint=endpoint, access_header=access_header,
                       gateway_token=gateway_token, client=client)


# --- the adapter ------------------------------------------------------------------


class _VeFaaSSandbox:
    """A veFaaS sandbox as :class:`~.sandbox_node.SandboxHandle`."""

    def __init__(self, conn: _Connection, sandbox_id: str,
                 metadata: Mapping[str, str] | None = None) -> None:
        self._conn = conn
        self.id = sandbox_id
        self.name = sandbox_id
        self.labels = dict(metadata or {})
        self._home = ""

    def _data_base(self) -> str:
        return self._conn.base_url.replace("{sandbox_id}", self.id)

    def _routing_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if "{sandbox_id}" not in self._conn.base_url:
            headers["X-Faas-Instance-Name"] = self.id
        if self._conn.access_header and self._conn.gateway_token:
            headers[self._conn.access_header] = self._conn.gateway_token
        return headers

    def alive(self) -> bool:
        info = self._conn.client.describe_sandbox(self._conn.function_id, self.id)
        return info is not None and str(info.get("Status") or "").lower() == "running"

    def home(self) -> str:
        if not self._home:
            rc, out = self.run("printf %s \"$HOME\"", timeout=30)
            if rc != 0 or not out.strip():
                raise ProviderUnavailableError(
                    f"vefaas: cannot read $HOME in {self.id}: {out}")
            self._home = out.strip()
        return self._home

    def upload(self, data: bytes, path: str) -> None:
        boundary = uuid.uuid4().hex
        body = (
            f"--{boundary}\r\n".encode("utf-8")
            + b'Content-Disposition: form-data; name="file"; filename="upload"\r\n'
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + data + b"\r\n"
            + f"--{boundary}\r\n".encode("utf-8")
            + b'Content-Disposition: form-data; name="path"\r\n\r\n'
            + path.encode("utf-8") + b"\r\n"
            + f"--{boundary}--\r\n".encode("utf-8")
        )
        url = f"{self._data_base().rstrip('/')}/v1/file/upload"
        headers = {**self._routing_headers(),
                   "Content-Type": f"multipart/form-data; boundary={boundary}"}
        status, _ = _http("POST", url, headers=headers, body=body, timeout=_DATA_TIMEOUT_S)
        if status >= 400:
            raise ProviderUnavailableError(f"vefaas: upload returned HTTP {status}")

    def download(self, path: str) -> bytes:
        url = f"{self._data_base().rstrip('/')}/v1/file/download?path={urllib.parse.quote(path)}"
        status, data = _http("GET", url, headers=self._routing_headers(), body=None,
                             timeout=_DATA_TIMEOUT_S)
        if status >= 400:
            raise ProviderUnavailableError(f"vefaas: download returned HTTP {status}")
        return data

    def _exec(self, command: str, *, timeout: int) -> tuple[int, str]:
        body = json.dumps({"command": command, "timeout": timeout,
                           "hard_timeout": timeout}).encode("utf-8")
        url = f"{self._data_base().rstrip('/')}/v1/bash/exec"
        status, data = _http("POST", url, headers=self._routing_headers(), body=body,
                             timeout=timeout + _EXEC_TIMEOUT_MARGIN_S)
        if status >= 400:
            raise ProviderUnavailableError(f"vefaas: exec returned HTTP {status}")
        try:
            result = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderUnavailableError(
                f"vefaas: exec returned an unparseable HTTP {status} response") from exc
        output = f"{result.get('stdout') or ''}{result.get('stderr') or ''}"
        status_text = str(result.get("status") or "")
        if status_text == "timed_out":
            return 124, output
        exit_code = result.get("exit_code")
        if status_text == "completed" and isinstance(exit_code, int) \
                and not isinstance(exit_code, bool):
            return exit_code, output
        # 'running' with no exit code (or any unknown status) is not success.
        return -1, output

    def run(self, command: str, *, timeout: int) -> tuple[int, str]:
        return self._exec(f"bash -lc {shlex.quote(command)}", timeout=timeout)

    def start_background(self, command: str) -> None:
        # An exec of a background process hangs unless all three streams are
        # redirected away from the exec's pipes. Launch straight through _exec
        # (not run(), which would re-wrap the already shell-quoted command), so
        # a launch that fails (non-zero rc) raises instead of idling until the
        # readiness wait times out.
        rc, out = self._exec(
            f"nohup bash -lc {shlex.quote(command)} </dev/null >/dev/null 2>&1 &",
            timeout=60)
        if rc != 0:
            raise ProviderUnavailableError(f"vefaas: background start exited {rc}: {out}")

    def endpoint(self, port: int) -> tuple[str, dict[str, str]]:
        base = self._data_base()
        return f"{base.rstrip('/')}/proxy/{port}", self._routing_headers()

    def delete(self, *, wait: bool) -> None:
        del wait  # kill is synchronous
        self._conn.client.kill_sandbox(self._conn.function_id, self.id)


class _VeFaaSListed:
    """A listed sandbox for the TTL sweep: id + labels, deleted by kill."""

    def __init__(self, conn: _Connection, info: Mapping[str, Any]) -> None:
        self.id = str(info.get("SandboxId") or info.get("Id") or "")
        self.name = self.id
        self.labels = _metadata(info)
        self._conn = conn

    def delete(self, *, wait: bool) -> None:
        del wait
        self._conn.client.kill_sandbox(self._conn.function_id, self.id)


class VeFaaSProvider(SandboxNodeProvider):
    name = NAME
    kind = "BytePlus veFaaS AIO sandbox per run (experimental)"
    sdk_module = ""
    credential_keys = ("BYTEPLUS_ACCESS_KEY_ID", "BYTEPLUS_SECRET_ACCESS_KEY")
    node_bind = "127.0.0.1"

    def boot_options(self, profile: Any, env: Mapping[str, str]) -> BootOptions:
        return VeFaaSOptions.resolve(profile, env).boot

    def spawn_sandbox(self, *, run_id: str, profile: Any,
                      env: Mapping[str, str], node_id: str = "") -> _VeFaaSSandbox:
        opts = VeFaaSOptions.resolve(profile, env)
        conn = _connection(env)
        envs = [{"Key": str(k), "Value": str(v)} for k, v in opts.env.items()]
        sandbox_id = conn.client.create_sandbox(
            conn.function_id, timeout_minutes=opts.timeout_minutes,
            metadata=run_labels(NAME, run_id, node_id), envs=envs,
            cpu_milli=opts.cpu_milli, memory_mb=opts.memory_mb)
        deadline = time.monotonic() + opts.boot.ready_timeout_s
        while True:
            info = conn.client.describe_sandbox(conn.function_id, sandbox_id)
            status = str(info.get("Status") or "").lower() if info is not None else ""
            if status == "running":
                break
            if status in _TERMINAL_STATES:
                conn.client.kill_sandbox(conn.function_id, sandbox_id)
                raise ProviderUnavailableError(
                    f"vefaas: sandbox {sandbox_id} entered terminal state {status!r} "
                    f"during boot")
            if time.monotonic() >= deadline:
                conn.client.kill_sandbox(conn.function_id, sandbox_id)
                raise ProviderUnavailableError(
                    f"vefaas: sandbox {sandbox_id} did not reach running within "
                    f"{opts.boot.ready_timeout_s:.0f}s")
            time.sleep(_POLL_INTERVAL_S)
        return _VeFaaSSandbox(conn, sandbox_id, _metadata(info))

    def find_run_sandbox(self, *, run_id: str, env: Mapping[str, str],
                         node_id: str = "") -> _VeFaaSSandbox | None:
        # No name to key on, so metadata IS the idempotency key (as in E2B). A
        # per-node lookup must add mo.node, or a sibling node's sandbox would be
        # returned and handed this node another node's machine.
        conn = _connection(env)
        query = {LABEL_PROVIDER: NAME, LABEL_RUN: run_id[:63]}
        if node_id:
            query[LABEL_NODE] = node_label(node_id)
        try:
            infos = conn.client.list_sandboxes(conn.function_id, metadata=query)
        except _NotFound:
            return None
        for info in infos:
            sid = str(info.get("SandboxId") or info.get("Id") or "")
            if not sid:
                continue
            if str(info.get("Status") or "").lower() in _TERMINAL_STATES:
                continue
            handle = self.get_sandbox(sid, env)
            if handle is None:
                continue
            # The ListSandboxes Metadata filter is an unverified vendor detail:
            # never trust it to have excluded another run's sandbox. Only a
            # describe whose labels carry every query item is this run's node.
            labels = dict(handle.labels or {})
            if not all(labels.get(k) == v for k, v in query.items()):
                continue
            return handle
        return None

    def get_sandbox(self, handle: str, env: Mapping[str, str]) -> _VeFaaSSandbox | None:
        conn = _connection(env)
        info = conn.client.describe_sandbox(conn.function_id, handle)
        return None if info is None else _VeFaaSSandbox(conn, handle, _metadata(info))

    def list_sandboxes(self, env: Mapping[str, str]) -> Iterable[_VeFaaSListed]:
        conn = _connection(env)
        query = {LABEL_SANDBOX: "1", LABEL_PROVIDER: NAME}
        try:
            infos = conn.client.list_sandboxes(conn.function_id, metadata=query)
        except _NotFound:
            return []
        # The ListSandboxes Metadata filter is an unverified vendor detail: never
        # trust it to have excluded another app's sandbox. Keep, client-side,
        # only items fully labelled as a mini-ork vefaas sandbox — exactly like
        # find_run_sandbox re-verifies mo.run — so a sweep can never kill a
        # sandbox in the same Sandbox App that mini-ork did not create.
        kept: list[_VeFaaSListed] = []
        for info in infos:
            labels = _metadata(info)
            if labels.get(LABEL_SANDBOX) == "1" and labels.get(LABEL_PROVIDER) == NAME:
                kept.append(_VeFaaSListed(conn, info))
        return kept


# --- provider_options -------------------------------------------------------------


# The connection knobs that used to be accepted inline as ``provider_options``.
# They are environment-only now; naming one fails closed pointing at the env var.
_REMOVED_INLINE_OPTIONS = {
    "function_id": "BYTEPLUS_VEFAAS_SANDBOX_APP_ID",
    "sandbox_base_url": "BYTEPLUS_VEFAAS_SANDBOX_BASE_URL",
    "region": "BYTEPLUS_REGION",
    "endpoint": "BYTEPLUS_VEFAAS_ENDPOINT",
    "access_header": "BYTEPLUS_VEFAAS_ACCESS_HEADER",
}


@dataclass(frozen=True)
class VeFaaSOptions:
    """``provider_options`` keys (all optional): ``timeout_minutes``, ``python``,
    ``bootstrap`` and ``ready_timeout_s``.

    The connection is environment-only (``BYTEPLUS_VEFAAS_SANDBOX_APP_ID``,
    ``BYTEPLUS_VEFAAS_SANDBOX_BASE_URL``, ``BYTEPLUS_REGION``,
    ``BYTEPLUS_VEFAAS_ENDPOINT``, ``BYTEPLUS_VEFAAS_ACCESS_HEADER``), because
    ``create``, ``attach``, ``release`` and ``reap`` run in separate processes
    that only see the environment. Naming a connection knob in
    ``provider_options`` fails closed naming the environment variable to set
    instead. See :func:`_connection`."""

    timeout_minutes: int = 0
    cpu_milli: int | None = None
    memory_mb: int | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    boot: BootOptions = field(default_factory=BootOptions)

    _KNOWN = frozenset({"timeout_minutes", "python", "bootstrap", "ready_timeout_s"})

    @classmethod
    def resolve(cls, profile: Any, env: Mapping[str, str]) -> "VeFaaSOptions":
        opts = dict(getattr(profile, "provider_options", None) or {})
        removed = sorted(set(opts) & set(_REMOVED_INLINE_OPTIONS))
        if removed:
            raise ProviderUnavailableError(
                "vefaas: " + "; ".join(
                    f"provider_options.{key!r} is not supported — set "
                    f"{_REMOVED_INLINE_OPTIONS[key]} in the environment instead"
                    for key in removed))
        unknown = sorted(set(opts) - cls._KNOWN)
        if unknown:
            raise ProviderUnavailableError(
                f"vefaas: unknown provider_options {unknown}; known: {sorted(cls._KNOWN)}")
        if str(getattr(profile, "network", "") or "full") == "allowlist":
            raise ProviderUnavailableError(
                "vefaas: network: allowlist is not wired for vefaas yet; use network: full")
        resources = dict(getattr(profile, "resources", None) or {})
        cpu_milli = None
        if resources.get("cpus") not in (None, ""):
            cpu_milli = int(float(resources["cpus"]) * 1000)
        memory_mb = None
        if resources.get("memory") not in (None, ""):
            memory_mb = memory_gib(resources["memory"], provider=NAME) * 1024
        timeout_minutes = int(opts.get("timeout_minutes") or ttl_minutes_default(env))
        timeout_minutes = max(3, min(1440, timeout_minutes))
        boot_opts = dict(opts)
        boot_opts.setdefault("python", "python3.11")
        return cls(
            timeout_minutes=timeout_minutes,
            cpu_milli=cpu_milli,
            memory_mb=memory_mb,
            env={str(k): str(v) for k, v in (getattr(profile, "env", None) or {}).items()},
            boot=BootOptions.from_profile(profile, boot_opts),
        )


register_node_provider(NAME, VeFaaSProvider)
