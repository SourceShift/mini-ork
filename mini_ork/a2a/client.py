"""A standard-library A2A client: one message to an external agent, poll to done.

This is the outbound counterpart to :mod:`mini_ork.web.routes.a2a`. A recipe
step names an Agent Card (or a base URL whose well-known card it can fetch),
sends one ``SendMessage``, and then polls ``GetTask`` until the task reaches a
terminal state — unless the agent answered with a direct Message, which
:func:`send` reports as such so the caller can skip polling entirely.

Only ``urllib`` and ``json`` from the standard library are used; there is no
``a2a-sdk``, ``httpx`` or ``requests`` dependency. Two security properties are
structural rather than advisory:

* **The URL policy is enforced before every fetch.** Traffic is ``https``, or
  ``http`` only to a loopback host; the resolved endpoint must share the card's
  host; redirects are refused rather than followed.
* **The bearer token never enters an exception or a log line.** Errors name a
  URL, a status code or the server's JSON-RPC error, never the request headers.

``_http_request`` is the one transport seam: it returns ``(status, body)`` and
tests replace it to drive the client against a fake or mini-ork's own route.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
import uuid
from contextvars import ContextVar
from urllib.parse import urlparse

__all__ = [
    "A2AClientError",
    "get",
    "normalise_state",
    "resolve_card",
    "resolve_endpoint",
    "send",
    "token_is_header_safe",
]

#: The largest response body the client will parse. A JSON-RPC task is small;
#: anything past a mebibyte is a server bug or an abusive peer.
MAX_RESPONSE_BYTES = 1024 * 1024

#: Plain ``http`` is only tolerated for a loopback host (the laptop tier).
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_CARD_SUFFIXES = ("/.well-known/agent-card.json", "/.well-known/agent.json")

#: Map every spelling of a task state onto the one lowercase name the handler
#: reasons about. v1.0 uses ``TASK_STATE_X``; v0.3 uses lowercase, sometimes
#: hyphenated (``input-required``).
_STATE_NAMES = frozenset(
    {
        "submitted",
        "working",
        "input_required",
        "completed",
        "failed",
        "canceled",
        "rejected",
        "auth_required",
    }
)

#: Terminal states: polling stops here.
TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})

#: States that interrupt polling and ask the caller for something.
ATTENTION_STATES = frozenset({"input_required", "auth_required"})


class A2AClientError(Exception):
    """A discovered card, URL policy or JSON-RPC failure the node must report."""


def normalise_state(state: object) -> str:
    """Map a v1.0 ``TASK_STATE_X`` or a v0.3 lowercase state to one name.

    Unknown (or absent) states map to ``"unknown"`` rather than being guessed at
    a terminal one.
    """
    text = str(state or "").strip()
    if text.upper().startswith("TASK_STATE_"):
        text = text[len("TASK_STATE_"):]
    text = text.lower().replace("-", "_")
    return text if text in _STATE_NAMES else "unknown"


# ── URL policy ───────────────────────────────────────────────────────────────


def _check_scheme(url: str) -> None:
    """Enforce ``https`` (or ``http`` to loopback) for ``url``.

    A malformed host (``https://[::1/a2a`` raises ``Invalid IPv6 URL``) becomes
    an :class:`A2AClientError` rather than a raw ``ValueError`` escaping the
    executor.
    """
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme
        hostname = parsed.hostname
    except ValueError as exc:
        raise A2AClientError(
            f"A2A URL is malformed: {type(exc).__name__}"
        ) from None
    if scheme == "https":
        return
    if scheme == "http" and hostname in LOOPBACK_HOSTS:
        return
    raise A2AClientError(
        f"refusing {scheme or 'unknown'}:// URL for host "
        f"{hostname or '?'}: use https, or http only to loopback"
    )


#: Control characters that make ``http.client`` refuse a header value. Its
#: ``ValueError`` embeds the value, so a token is checked before it is built
#: into a header and can never reach an exception.
_CONTROL_CHARS = frozenset(chr(code) for code in range(0x20)) | {"\x7f"}


def token_is_header_safe(token: object) -> bool:
    """True when ``token`` can be sent as an ``Authorization`` header value.

    ``http.client.putheader`` raises ``ValueError("Invalid header value b'Bearer
    <token>'")`` for a CR or LF (a stray CR from a CRLF secrets file, a Windows
    tool) and ``UnicodeEncodeError`` for non-latin-1 text — both echo the value.
    A resolved credential is therefore checked first, so the token never reaches
    a header or an exception message.
    """
    if not isinstance(token, str) or not token:
        return False
    try:
        token.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return not any(ch in _CONTROL_CHARS for ch in token)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect handler that refuses instead of following.

    Passing this to :func:`urllib.request.build_opener` suppresses the default
    redirect handler (``build_opener`` skips a default whose type is already
    supplied), so a 3xx reaches :meth:`redirect_request` and becomes an error.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise A2AClientError(
            f"refusing redirect ({code}) from {req.get_full_url()} to {newurl}"
        )


_OPENER = urllib.request.build_opener(_NoRedirect)


def _read_capped(response) -> bytes:
    """Read ``response`` but refuse a body over :data:`MAX_RESPONSE_BYTES`."""
    declared = response.headers.get("Content-Length")
    if declared is not None:
        try:
            if int(declared) > MAX_RESPONSE_BYTES:
                raise A2AClientError(
                    f"response is {declared} bytes, over the "
                    f"{MAX_RESPONSE_BYTES}-byte cap"
                )
        except ValueError:
            pass
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise A2AClientError(
            f"response body exceeds the {MAX_RESPONSE_BYTES}-byte cap"
        )
    return body


def _transport_reason(exc: object) -> str:
    """A short description of a socket/HTTP transport exception.

    Only pass exceptions whose text is known to be header-free: an ``OSError``
    or an ``http.client.HTTPException``. A ``ValueError`` is **not** safe here
    — ``http.client`` raises one with the rejected header value (and therefore a
    bearer token) quoted inside it — so it is described by its class alone in
    :func:`_http_request`.
    """
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def _read_body(response, url: str) -> bytes:
    """Read a response body, translating socket/HTTP failures to A2AClientError."""
    try:
        return _read_capped(response)
    except A2AClientError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise A2AClientError(
            f"request to {url} failed: {_transport_reason(exc)}"
        ) from None


def _reject_redirect(status: int, url: str) -> None:
    """Refuse a 3xx that a transport seam returned instead of raising."""
    if 300 <= status < 400:
        raise A2AClientError(f"refusing redirect ({status}) from {url}")


def _http_request(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[int, bytes]:
    """Perform one HTTP request; return ``(status, body)``.

    This is the transport seam. The default goes through a redirect-refusing
    :mod:`urllib` opener; tests replace it to serve the call from a fake or from
    mini-ork's own A2A route without opening a socket.

    Every transport failure — a blocked read (``TimeoutError``), a reset or
    aborted connection (``OSError`` / ``http.client.HTTPException``), a bad URL
    (``ValueError``) — is translated to :class:`A2AClientError`, so a slow or
    flaky agent fails the node with a reason instead of crashing it.

    A ``ValueError`` is deliberately *not* described from ``str(exc)``: one
    raised while sending headers carries the header value, which may be a
    bearer token.
    """
    try:
        request = urllib.request.Request(
            url,
            data=data,
            headers=dict(headers or {}),
            method="POST" if data is not None else "GET",
        )
    except ValueError as exc:
        raise A2AClientError(
            f"invalid request URL {url}: {type(exc).__name__}"
        ) from None
    try:
        response = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # 4xx/5xx are inspectable results (the card fallback needs the status).
        # A 3xx with a Location is refused by _NoRedirect before reaching here;
        # one urllib does not intercept (300, 304, a 301/302 with no Location)
        # arrives as an HTTPError and must be refused too.
        try:
            _reject_redirect(int(exc.code), url)
            return int(exc.code), _read_body(exc, url)
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        raise A2AClientError(
            f"request to {url} failed: {_transport_reason(exc.reason)}"
        ) from None
    except (OSError, http.client.HTTPException) as exc:
        raise A2AClientError(
            f"request to {url} failed: {_transport_reason(exc)}"
        ) from None
    except ValueError as exc:
        # http.client raises ValueError for a header value it refuses to send,
        # and its message quotes that value. Name the class, never the text.
        raise A2AClientError(
            f"request to {url} failed: {type(exc).__name__} "
            "(a URL or header value was refused)"
        ) from None
    try:
        try:
            status = int(getattr(response, "status", None) or response.getcode())
        except (TypeError, ValueError) as exc:
            raise A2AClientError(
                f"request to {url} returned no status: {_transport_reason(exc)}"
            ) from None
        _reject_redirect(status, url)
        return status, _read_body(response, url)
    finally:
        response.close()


def _decode_json(raw: bytes) -> dict:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except RecursionError:
        raise A2AClientError("response JSON is nested too deeply") from None
    except (ValueError, UnicodeDecodeError):
        raise A2AClientError("response is not valid JSON") from None
    if not isinstance(payload, dict):
        raise A2AClientError("response is not a JSON object")
    return payload


def _card_endpoint(card: dict) -> str:
    """The JSON-RPC endpoint a card advertises (v1.0 first, then v0.3)."""
    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list) and interfaces:
        first = interfaces[0]
        if isinstance(first, dict):
            url = first.get("url")
            if isinstance(url, str) and url.strip():
                return url.strip()
    url = card.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    raise A2AClientError("Agent Card advertises no endpoint URL")


def _fetch_card(fetch, card_url: str, *, timeout_s: float | None,
                fallback_url: str | None = None) -> tuple[dict, str]:
    """GET a card; on a 404 with a ``fallback_url``, try that instead."""
    status, body = fetch(card_url, timeout=timeout_s)
    if status == 404 and fallback_url is not None:
        status, body = fetch(fallback_url, timeout=timeout_s)
        card_url = fallback_url
    _reject_redirect(status, card_url)
    if status >= 400:
        raise A2AClientError(f"Agent Card fetch failed with HTTP {status}")
    return _decode_json(body), card_url


#: The card captured by the fetch that just resolved an endpoint. ``resolve_card``
#: installs a sink while it calls ``resolve_endpoint``; every other caller sees
#: ``None``. This keeps the capture off the public signatures — and, because
#: ``resolve_card`` still routes through ``resolve_endpoint``, callers that
#: instrument or replace the endpoint resolver keep working.
_CARD_SINK: ContextVar[dict | None] = ContextVar("a2a_card_sink", default=None)


def _resolve(agent_url: str, *, fetch=None,
             timeout_s: float | None = None) -> tuple[str, dict]:
    """Resolve ``agent_url`` to ``(endpoint, card)`` in one fetch."""
    if not isinstance(agent_url, str) or not agent_url.strip():
        raise A2AClientError("agent_url is empty")
    agent_url = agent_url.strip()
    _check_scheme(agent_url)

    fetch = fetch or _http_request
    base = agent_url.rstrip("/")
    if base.endswith(_CARD_SUFFIXES):
        card, card_url = _fetch_card(fetch, agent_url, timeout_s=timeout_s)
    else:
        card, card_url = _fetch_card(
            fetch,
            base + "/.well-known/agent-card.json",
            timeout_s=timeout_s,
            fallback_url=base + "/.well-known/agent.json",
        )

    endpoint = _card_endpoint(card)
    _check_scheme(endpoint)
    card_host = urlparse(card_url).hostname
    endpoint_host = urlparse(endpoint).hostname
    if endpoint_host != card_host:
        raise A2AClientError(
            f"Agent Card at {card_host} advertises endpoint host "
            f"{endpoint_host}; a card may not redirect traffic to another host"
        )
    return endpoint, card


def resolve_endpoint(
    agent_url: str, *, fetch=None, timeout_s: float | None = None
) -> str:
    """Resolve ``agent_url`` to the agent's JSON-RPC endpoint.

    ``agent_url`` may be an explicit card URL or a base URL. The scheme policy
    runs *before* any fetch; the resolved endpoint is then required to share the
    card's host so a card cannot redirect traffic elsewhere.

    ``timeout_s`` bounds each card fetch (``None`` inherits urllib's behaviour);
    a caller that polls should pass its request timeout so a card host that
    accepts and then never answers cannot hang the node indefinitely.
    """
    endpoint, card = _resolve(agent_url, fetch=fetch, timeout_s=timeout_s)
    sink = _CARD_SINK.get()
    if sink is not None:
        sink.clear()
        sink.update(card)
    return endpoint


def resolve_card(
    agent_url: str, *, fetch=None, timeout_s: float | None = None
) -> tuple[str, dict]:
    """Resolve ``agent_url`` to ``(endpoint, card)`` in a single fetch.

    The a2a node scans the card (tool-definition poisoning) before it sends
    anything, so it needs both values from the same discovery. ``resolve_endpoint``
    remains the endpoint-only form.
    """
    sink: dict = {}
    previous = _CARD_SINK.get()
    _CARD_SINK.set(sink)
    try:
        endpoint = resolve_endpoint(agent_url, fetch=fetch, timeout_s=timeout_s)
    finally:
        _CARD_SINK.set(previous)
    if not sink:
        # A resolvable card always carries its endpoint URL, so an empty sink
        # means the card never reached the sink — ``resolve_endpoint`` was
        # replaced by an instrumented wrapper or a test double. Failing closed
        # is the point: the node scans this card before it sends anything, and
        # an unscanned card must not let the node proceed.
        raise A2AClientError(
            "card resolution returned no card; the Agent Card could not be "
            "scanned"
        )
    return endpoint, dict(sink)


# ── JSON-RPC calls ───────────────────────────────────────────────────────────


def _rpc_call(
    endpoint: str,
    method: str,
    params: dict,
    *,
    token: str | None,
    timeout_s: float,
    fetch=None,
) -> dict:
    payload = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": params,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "A2A-Version": "1.0",
    }
    if token:
        if not token_is_header_safe(token):
            # The value is not echoed: it is the credential.
            raise A2AClientError(
                "credential cannot be sent in an HTTP header "
                "(it has a control character or non-latin-1 text)"
            )
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload).encode("utf-8")
    fetch = fetch or _http_request
    status, raw = fetch(endpoint, data=body, headers=headers, timeout=timeout_s)
    _reject_redirect(status, endpoint)
    if status >= 400:
        raise A2AClientError(f"{method} failed with HTTP {status}")
    envelope = _decode_json(raw)
    error = envelope.get("error")
    if isinstance(error, dict):
        raise A2AClientError(
            f"JSON-RPC error {error.get('code')}: {error.get('message')}"
        )
    result = envelope.get("result")
    if isinstance(result, dict):
        task = result.get("task")
        if isinstance(task, dict):
            return task
        return result
    raise A2AClientError(f"{method} returned no result")


def _normalise_reply(reply: dict) -> dict:
    """Classify one ``SendMessage`` result as a Task or a Message envelope.

    A2A lets an agent answer with either, so the caller never has to guess which
    arrived. ``_rpc_call`` has already unwrapped a v1 ``{"task": ...}`` result;
    this sees a bare Task, a Message, or a v1 ``{"message": ...}`` wrapper.
    """
    wrapped = reply.get("message")
    if isinstance(wrapped, dict):
        return {"kind": "message", "message": wrapped}
    if "status" in reply:
        if not str(reply.get("id") or "").strip():
            raise A2AClientError("agent returned a task without an id")
        return {"kind": "task", "task": reply}
    if reply.get("kind") == "message" or ("parts" in reply and "role" in reply):
        return {"kind": "message", "message": reply}
    raise A2AClientError("agent returned neither a Task nor a Message")


def send(
    endpoint: str,
    text: str,
    *,
    skill: str | None,
    token: str | None,
    timeout_s: float,
    fetch=None,
) -> dict:
    """Send one user message; return the reply as a tagged envelope.

    The reply is normalized to one of::

        {"kind": "task", "task": <Task>}        # poll it for the outcome
        {"kind": "message", "message": <Message>}  # the answer itself

    Both the v1.0 wrapped form (``{"task": ...}`` / ``{"message": ...}``) and a
    bare object are accepted (a Task with ``id`` and ``status``, or a Message
    with ``kind: "message"`` — or ``parts`` and ``role`` and no ``status``).
    Anything else, and a Task without a non-empty ``id``, raises
    :class:`A2AClientError`.
    """
    message: dict = {
        "role": "ROLE_USER",
        "parts": [{"text": str(text)}],
        "messageId": str(uuid.uuid4()),
    }
    params: dict = {"message": message}
    if skill:
        params["metadata"] = {"skill": skill}
    reply = _rpc_call(
        endpoint, "SendMessage", params,
        token=token, timeout_s=timeout_s, fetch=fetch,
    )
    return _normalise_reply(reply)


def get(
    endpoint: str,
    task_id: str,
    *,
    token: str | None,
    timeout_s: float,
    fetch=None,
) -> dict:
    """Fetch the current Task for ``task_id``."""
    return _rpc_call(
        endpoint, "GetTask", {"id": task_id},
        token=token, timeout_s=timeout_s, fetch=fetch,
    )
