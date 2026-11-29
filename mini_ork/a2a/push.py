"""A2A push notifications: URL policy, webhook delivery and the notifier.

A caller that cannot hold an SSE stream open registers a webhook; this module
POSTs each task update to it. Three concerns live here so the route module stays
about JSON-RPC:

* :func:`check_push_url` — the per-tier URL policy. Both tiers require a host,
  forbid userinfo and honour ``push_allowed_hosts``; the simple tier allows
  ``http`` only to loopback, while the secure tier is ``https`` only and refuses
  a host that resolves to any non-public address. Delivery calls it again right
  before connecting, so a DNS change after registration cannot reach internal
  addresses.
* :func:`deliver_due` — one delivery pass over every task with push configs. It
  computes the task's current state exactly as ``GetTask`` does, posts the
  updates the task's stored protocol version expects, retries a failure with
  exponential backoff, disables a config after eight consecutive failures and
  removes a task's configs once its terminal update is delivered.
* :func:`ensure_notifier` — at most one daemon thread per process that calls
  :func:`deliver_due` every ``push_poll_seconds``. The guard is per process,
  not per home: deployments must run one server process per ``<home>`` (or a
  single worker), otherwise each process sends its own copies of every update
  and the notifiers race the same backoff state. ``docs/operator/a2a.md``
  states the same requirement for operators.

The transport, the resolver and the clock are module-level seams so tests never
touch the network, real DNS or a real clock. A token is stored only so it can be
sent back to the caller's webhook in ``X-A2A-Notification-Token``; it is never
part of a returned record, a log line or an error string.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from mini_ork.a2a import protocol, store
from mini_ork.a2a.config import A2AConfigError, load_config

__all__ = ["PushUrlError", "check_push_url", "deliver_due", "ensure_notifier"]

logger = logging.getLogger(__name__)

#: Network / policy constants.
_TIMEOUT_SECONDS = 10
_MAX_RESPONSE_BYTES = 64 * 1024
_BACKOFF_BASE_SECONDS = 5.0
_MAX_BACKOFF_SECONDS = 600.0
_MAX_FAILURES = 8
_MAX_TOKEN_LENGTH = 256
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: Seams — tests monkeypatch these instead of touching the network or a clock.
_getaddrinfo = socket.getaddrinfo
_clock = time.time


class PushUrlError(Exception):
    """A push URL the policy refuses. The route maps it to ``-32602``."""


# ── URL policy ───────────────────────────────────────────────────────────────


def _allowed_hosts(cfg: object) -> set[str]:
    raw = getattr(cfg, "push_allowed_hosts", None) or ()
    return {str(host).strip().lower() for host in raw if str(host).strip()}


def _address_is_forbidden(ip: object) -> bool:
    """Whether one resolved address is not a public destination.

    ``is_global`` is the strict test: it excludes the ranges the explicit
    predicates below name *and* shared/non-public blocks such as CGNAT
    (``100.64.0.0/10``), benchmarking and documentation ranges.
    """
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _refuse_non_public_resolution(host: str) -> None:
    """Refuse ``host`` when *any* address it resolves to is non-public."""
    try:
        infos = _getaddrinfo(host, None)
    except OSError:
        raise PushUrlError(f"push URL host {host!r} does not resolve") from None
    if not infos:
        raise PushUrlError(f"push URL host {host!r} does not resolve")
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise PushUrlError(
                f"push URL host {host!r} resolved to an invalid address"
            ) from None
        if _address_is_forbidden(ip):
            raise PushUrlError(
                f"push URL host {host!r} resolves to a non-public address"
            )


def check_push_url(url: object, cfg: object) -> None:
    """Validate a push URL for ``cfg``'s tier, or raise :class:`PushUrlError`.

    Rules shared by both tiers: a non-empty URL with a host, no userinfo, and —
    when ``push_allowed_hosts`` is non-empty — a host on that list. The simple
    tier accepts ``https`` anywhere and ``http`` only to loopback. The secure
    tier is ``https`` only and resolves the host, refusing it when any address
    is not globally routable (private, loopback, link-local, multicast,
    reserved, unspecified, CGNAT, benchmarking or documentation ranges).
    """
    if not isinstance(url, str) or not url.strip():
        raise PushUrlError("push URL must be a non-empty string")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise PushUrlError("push URL is malformed") from None
    if parsed.username is not None or parsed.password is not None:
        raise PushUrlError("push URL must not contain userinfo")
    host = parsed.hostname
    if not host:
        raise PushUrlError("push URL must include a host")
    host = host.lower()

    allowed = _allowed_hosts(cfg)
    if allowed and host not in allowed:
        raise PushUrlError("push URL host is not in push_allowed_hosts")

    scheme = (parsed.scheme or "").lower()
    tier = getattr(cfg, "tier", "simple")
    if tier == "secure":
        if scheme != "https":
            raise PushUrlError("the secure tier requires https push URLs")
        _refuse_non_public_resolution(host)
        return
    if scheme == "https":
        return
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return
    raise PushUrlError(
        "push URL must be https (http is allowed only for loopback in the "
        "simple tier)"
    )


# ── shared with the route module ─────────────────────────────────────────────


def _run_row(home: Path, run_id: str) -> dict | None:
    """The run row ``GetTask`` reads; imported lazily to avoid a cycle."""
    from mini_ork.web.routes.a2a import _run_row as routes_run_row

    return routes_run_row(home, run_id)


def _read_profile(home: Path, run_id: str) -> dict:
    """The run profile ``GetTask`` reads; imported lazily to avoid a cycle."""
    from mini_ork.web.routes.a2a import _read_profile as routes_read_profile

    return routes_read_profile(home, run_id)


def _task_state(entry: dict, row: dict | None, profile: dict | None) -> str:
    """The one state computation ``GetTask`` and the stream use.

    Imported lazily to avoid a cycle; calling it (rather than repeating its
    body) is what keeps push from drifting away from ``GetTask``.
    """
    from mini_ork.web.routes.a2a import _task_state as routes_task_state

    return routes_task_state(entry, row, profile)


# ── transport seam ───────────────────────────────────────────────────────────


class _StdlibResponse:
    """The minimal response surface :func:`_status_code` reads."""

    def __init__(self, status: int) -> None:
        self.status_code = status
        self.status = status


def _http_post(url, *, data, headers, timeout, allow_redirects):
    """POST once with the standard library, never following a redirect."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return _StdlibResponse(int(response.status))
    except urllib.error.HTTPError as exc:
        return _StdlibResponse(int(exc.code))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"push delivery failed: {exc.reason}") from None


_transport = _http_post


def _status_code(response: object) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(response, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            value = getcode()
        except Exception:  # noqa: BLE001 — a broken response is "unknown"
            # fallback-guard: allow: an unreadable status is the documented
            # "unknown" sentinel; the caller treats it as a delivery failure.
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _drain(response: object) -> None:
    """Read at most 64 KiB of the response body; the rest is ignored."""
    reader = getattr(response, "read", None)
    if callable(reader):
        try:
            reader(_MAX_RESPONSE_BYTES)
        except Exception:  # noqa: BLE001 — a body we cannot read is irrelevant
            # fallback-guard: allow: draining is best-effort; the status code
            # already decided the outcome, so an unreadable body changes nothing.
            return


# ── delivery state helpers ───────────────────────────────────────────────────


def _configs(entry: dict) -> list:
    raw = entry.get("push_configs")
    return list(raw) if isinstance(raw, list) else []


def _attempt_count(config: dict) -> int:
    value = config.get("attempt")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _message_hash(message: object) -> str | None:
    """A stable hash of a status message, or ``None`` when there is none."""
    if message is None:
        return None
    try:
        rendered = json.dumps(message, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _redact(text: object, token: str | None) -> str:
    """Keep a token out of anything persisted (defensive: it is header-only)."""
    rendered = text if isinstance(text, str) else str(text)
    if token:
        rendered = rendered.replace(token, "***")
    return rendered


def _record(task_id: str, config_id: object, status: str, attempt: int) -> dict:
    return {
        "task_id": task_id,
        "config_id": config_id,
        "status": status,
        "attempt": attempt,
    }


def _mark_failure(config: dict, now: float, reason: str, token: str | None) -> None:
    failures = int(config.get("failures") or 0) + 1
    config["failures"] = failures
    config["last_error"] = _redact(reason, token)
    gap = min(_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)), _MAX_BACKOFF_SECONDS)
    config["next_attempt_at"] = now + gap
    if failures >= _MAX_FAILURES:
        config["disabled"] = (
            f"disabled after {failures} consecutive push delivery failures"
        )


def _mark_delivered(config: dict, state: str, message_hash: str | None) -> None:
    config["failures"] = 0
    config["last_state"] = state
    config["last_message_hash"] = message_hash
    config.pop("next_attempt_at", None)
    config.pop("last_error", None)
    # The terminal update is through; the artifact marker has no further use.
    config.pop("artifact_state", None)


#: Fields a delivery pass owns on a config. The write-back copies exactly these
#: from the pass's snapshot, so a config's identity (url, token) is never taken
#: from a stale read.
_DELIVERY_FIELDS = (
    "attempt",
    "failures",
    "last_error",
    "next_attempt_at",
    "disabled",
    "last_state",
    "last_message_hash",
    "artifact_state",
)


def _updates_for(
    state: str,
    row: dict | None,
    profile: dict | None,
    version: str,
    task_id: str,
    context_id: str,
    recipe: object,
) -> list[dict]:
    """The event bodies to POST, in order: an artifact first on completion."""
    updates: list[dict] = []
    if state in (protocol.TASK_STATE_COMPLETED, protocol.TASK_STATE_FAILED) and row:
        updates.append(
            protocol.build_artifact_update(
                task_id=task_id,
                context_id=context_id,
                row=row,
                recipe=recipe,
                run_id=task_id,
                version=version,
            )
        )
    updates.append(
        protocol.build_status_update(
            task_id=task_id,
            context_id=context_id,
            state=state,
            profile=profile,
            version=version,
            final=protocol.is_terminal_state(state),
        )
    )
    return updates


# ── delivery ─────────────────────────────────────────────────────────────────


def _deliver_config(
    *,
    post,
    cfg,
    task_id: str,
    config: dict,
    state: str,
    message_hash: str | None,
    row: dict | None,
    profile: dict | None,
    version: str,
    context_id: str,
    recipe: object,
    now: float,
    records: list[dict],
) -> bool:
    """Deliver one config's due update. Returns whether the config changed."""
    config_id = config.get("id")
    token = config.get("token") if isinstance(config.get("token"), str) else None

    if config.get("disabled"):
        return False
    if (
        config.get("last_state") == state
        and config.get("last_message_hash") == message_hash
    ):
        return False
    next_at = config.get("next_attempt_at")
    if (
        isinstance(next_at, (int, float))
        and not isinstance(next_at, bool)
        and now < float(next_at)
    ):
        return False

    url = config.get("url")
    try:
        check_push_url(url, cfg)
    except PushUrlError as exc:
        config["attempt"] = _attempt_count(config) + 1
        _mark_failure(config, now, str(exc), token)
        records.append(_record(task_id, config_id, "blocked", config["attempt"]))
        return True

    for update in _updates_for(
        state, row, profile, version, task_id, context_id, recipe
    ):
        is_artifact = "artifactUpdate" in update or (
            update.get("kind") == "artifact-update"
        )
        if is_artifact and config.get("artifact_state") == state:
            # This artifact was accepted before a later POST failed; do not
            # make the webhook receive it twice on the retry.
            continue
        body = json.dumps(update).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-A2A-Notification-Token"] = token
        config["attempt"] = _attempt_count(config) + 1
        attempt = config["attempt"]
        try:
            response = post(
                url,
                data=body,
                headers=headers,
                timeout=_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except Exception as exc:  # noqa: BLE001 — any transport fault is a retry
            _mark_failure(config, now, str(exc), token)
            records.append(_record(task_id, config_id, "failed", attempt))
            return True
        code = _status_code(response)
        _drain(response)
        if code is None or not 200 <= code < 300:
            _mark_failure(config, now, f"HTTP {code}", token)
            records.append(_record(task_id, config_id, "failed", attempt))
            return True
        if is_artifact:
            config["artifact_state"] = state
        records.append(_record(task_id, config_id, "delivered", attempt))

    _mark_delivered(config, state, message_hash)
    return True


def _merge_delivery_state(
    snapshot: list, live: list, dropped_ids: set
) -> list:
    """Merge a pass's delivery fields onto the task's live config list.

    ``snapshot`` is what the pass read at the start, mutated in place as it
    delivered. ``live`` is what the store holds under the write lock *now*.
    The pass must not overwrite a concurrent change, so:

    * a config whose terminal update was delivered (``dropped_ids``) is gone;
    * a config only in ``live`` was created during the pass — keep it verbatim;
    * a config only in ``snapshot`` was deleted during the pass — stay deleted;
    * a config in both keeps its identity and takes the delivery fields.
    """
    by_id = {
        config.get("id"): config
        for config in snapshot
        if isinstance(config, dict)
    }
    merged: list = []
    for config in live:
        if not isinstance(config, dict):
            merged.append(config)
            continue
        config_id = config.get("id")
        if config_id in dropped_ids:
            continue
        fresh = by_id.get(config_id)
        if fresh is not None:
            for field in _DELIVERY_FIELDS:
                if field in fresh:
                    config[field] = fresh[field]
                else:
                    config.pop(field, None)
        merged.append(config)
    return merged


def _save_configs(
    home: Path, task_id: str, snapshot: list, dropped_ids: set
) -> None:
    def mutate(entry: dict) -> bool:
        entry["push_configs"] = _merge_delivery_state(
            snapshot, _configs(entry), dropped_ids
        )
        return True

    try:
        store.mutate_entry(home, task_id, mutate)
    except Exception:  # noqa: BLE001 — a failed write must not kill the pass
        logger.debug("a2a push: could not persist configs for %s", task_id)


def deliver_due(
    home: object, *, now: float | None = None, transport=None
) -> list[dict]:
    """Deliver every due task update once.

    Returns one record per POST attempt, ``{"task_id", "config_id", "status",
    "attempt"}`` and never a token. A pass is a no-op when A2A is disabled or
    its config is invalid.
    """
    home = Path(home)
    try:
        cfg = load_config(home)
    except A2AConfigError:
        logger.debug("a2a push: config invalid; skipping this pass")
        return []
    if not cfg.enabled:
        return []

    clock = now if now is not None else _clock()
    post = transport if transport is not None else _transport
    records: list[dict] = []

    for task_id, entry in list(store.read_store(home).items()):
        configs = _configs(entry)
        if not configs:
            continue
        version = entry.get("a2a_version")
        if version not in ("1.0", "0.3"):
            version = "1.0"
        context_id = str(entry.get("context_id") or task_id)
        recipe = entry.get("skill")
        row = _run_row(home, task_id)
        profile = _read_profile(home, task_id)
        state = _task_state(entry, row, profile)
        status = protocol.build_status(state, profile, version)
        message_hash = _message_hash(status.get("message"))

        changed = False
        for config in configs:
            if not isinstance(config, dict):
                continue
            if _deliver_config(
                post=post,
                cfg=cfg,
                task_id=task_id,
                config=config,
                state=state,
                message_hash=message_hash,
                row=row,
                profile=profile,
                version=version,
                context_id=context_id,
                recipe=recipe,
                now=clock,
                records=records,
            ):
                changed = True

        dropped: set = set()
        if protocol.is_terminal_state(state):
            # The terminal update went through, or the config can never be
            # attempted again (disabled) — either way it is dead weight that
            # would otherwise make every later pass re-read this task.
            dropped = {
                config.get("id")
                for config in configs
                if isinstance(config, dict)
                and (
                    config.get("last_state") == state
                    or bool(config.get("disabled"))
                )
            }
            if dropped:
                changed = True
        if changed:
            _save_configs(home, task_id, configs, dropped)

    return records


# ── notifier thread ──────────────────────────────────────────────────────────

_notifier_lock = threading.Lock()
_notifier_thread: threading.Thread | None = None
_notifier_halt = threading.Event()


def _notifier_loop(home: Path) -> None:
    while True:
        try:
            interval = max(1, int(load_config(home).push_poll_seconds))
        except Exception:  # noqa: BLE001 — a bad config must not kill the loop
            logger.debug("a2a push: config unreadable; polling in 5s")
            interval = 5
        try:
            deliver_due(home)
        except Exception:  # noqa: BLE001 — one bad pass must not kill the loop
            logger.exception("a2a push: notifier iteration failed")
        if _notifier_halt.wait(interval):
            return


def ensure_notifier(home: object) -> threading.Thread | None:
    """Start the per-process notifier thread if it is not already running."""
    global _notifier_thread
    home = Path(home)
    with _notifier_lock:
        if _notifier_thread is not None and _notifier_thread.is_alive():
            return _notifier_thread
        thread = threading.Thread(
            target=_notifier_loop,
            args=(home,),
            name="a2a-push-notifier",
            daemon=True,
        )
        _notifier_thread = thread
        thread.start()
        return thread
