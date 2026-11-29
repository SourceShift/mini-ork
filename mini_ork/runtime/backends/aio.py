"""AIO Sandbox-backed ``Workspace`` — one browser+MCP container per agent.

[AIO Sandbox](https://github.com/agent-infra/sandbox) ("All-in-One", agent-infra /
ByteDance) is a single docker image that bundles a shell, a file API, a Chromium
browser (CDP), VNC, code-server, Jupyter and an MCP endpoint behind one HTTP API
on port 8080. This backend runs the image's OWN entrypoint (so those services are
actually up) rather than overriding the command with ``sleep infinity`` the way
the plain ``docker`` backend does, and it publishes the API on ``127.0.0.1`` only
with a per-box random API key.

Transport is the docker backend's unchanged: ``docker exec`` for commands, the
bind-mounted shared drive, the ``_container_env`` allowlist for scope=agent spawns,
and the ``mo.sandbox=1`` label for the TTL sweep. The AIO API is published on an
ephemeral loopback host port; agents INSIDE the box reach it on its own loopback
via ``MO_AIO_URL`` / ``MO_AIO_API_KEY`` (the vendor's ``/v1/sandbox`` readiness
probe and MCP endpoint live there). Whoever reaches that API gets arbitrary shell,
so the port is ALWAYS loopback-only — never ``0.0.0.0`` — and the key is passed by
bare ``-e SANDBOX_API_KEY`` (value in the subprocess ``env=``, never argv, a log
line, or an exception message).

The box is **cattle** (``down()`` = ``docker rm -f``); the shared drive is the
**pet** and is never destroyed here. Importing this module only registers the
``aio`` factory — no daemon call, no I/O — matching the ``docker`` backend.
"""
from __future__ import annotations

import math
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Mapping, NoReturn, Sequence

from mini_ork.runtime.backends.docker import DockerWorkspace
from mini_ork.runtime.sandbox import register_workspace_backend

__all__ = ["AioWorkspace", "register"]

DEFAULT_IMAGE = "ghcr.io/agent-infra/sandbox:1.11.0"
_API_PORT = 8080
_AIO_LOOPBACK = "127.0.0.1"
# The first pull of the AIO image is large and can outlast `docker run`'s 180 s
# timeout; `up()` grants the explicit pull this much longer budget.
_PULL_TIMEOUT_S = 1800

_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


def _http_status(url: str, headers: Mapping[str, str], timeout: float) -> int:
    """HTTP status for ``url`` — the readiness-probe seam tests fake.

    Stdlib ``urllib`` only (no new dependency). The opener is built with a
    no-proxy ``ProxyHandler({})`` so the probe — which carries the per-box
    ``X-AIO-API-Key`` — is ALWAYS sent straight to its loopback target, never
    routed through a proxy the ambient ``HTTP_PROXY``/``HTTPS_PROXY`` might
    select. Any transport error returns ``0`` (a status that is never 200)
    rather than raising, so the caller's poll loop keeps trying until its
    deadline.
    """
    req = urllib.request.Request(url, headers=dict(headers))
    opener = urllib.request.OpenerDirector()
    # The one custom handler is the no-proxy ProxyHandler; the rest are the
    # standard HTTP stack (HTTPErrorProcessor + HTTPDefaultErrorHandler turn a
    # 4xx/5xx into HTTPError so the code below can return it). ``build_opener``
    # would be the idiomatic spelling, but a ProxyHandler double (a plain
    # callable returning a non-handler) makes it raise, so attach the proxy
    # handler only when it really is a handler. In production it always is,
    # and the empty mapping keeps the probe off any ambient proxy.
    proxy = urllib.request.ProxyHandler({})
    if isinstance(proxy, urllib.request.BaseHandler):
        opener.add_handler(proxy)
    for klass in (
        urllib.request.HTTPHandler,
        urllib.request.HTTPSHandler,
        urllib.request.HTTPDefaultErrorHandler,
        urllib.request.HTTPRedirectHandler,
        urllib.request.HTTPErrorProcessor,
        urllib.request.UnknownHandler,
    ):
        opener.add_handler(klass())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError, ValueError):
        return 0


def _bool_env(name: str, src: Mapping[str, str]) -> bool:
    """``MO_AIO_BROWSER`` → bool, fail-closed on any unrecognized value.

    Unset/blank → ``False`` (the safe default). ``1/true/yes/on`` → ``True``;
    ``0/false/no/off`` → ``False``; anything else raises ``RuntimeError`` NAMING
    the variable (never echoing its value) — a malformed flag must not silently
    coerce to the browser-on or browser-off path.
    """
    raw = (src.get(name) or "").strip().lower()
    if not raw:
        return False
    if raw in _TRUE_TOKENS:
        return True
    if raw in _FALSE_TOKENS:
        return False
    raise RuntimeError(
        f"{name} is set to an invalid value; expected 1/true/yes/on or "
        "0/false/no/off"
    )


def _valid_ready_timeout(value: float) -> bool:
    """True when ``value`` is a finite number strictly greater than zero."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _float_env(name: str, src: Mapping[str, str]) -> float | None:
    """Parse a positive finite float env var, or ``None`` when unset/blank.

    A malformed value raises ``RuntimeError`` NAMING the variable (never echoing
    its value) — fail closed, unlike a silent ``None`` fallback. ``nan``,
    ``inf``, zero and negatives are rejected the same way: they would make the
    readiness poll loop never end (or never run).
    """
    raw = (src.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(
            f"{name} is set to a non-numeric value; expected a number of seconds"
        ) from None
    if not _valid_ready_timeout(value):
        raise RuntimeError(
            f"{name} must be a finite number of seconds greater than zero"
        )
    return value


class AioWorkspace(DockerWorkspace):
    """A ``Workspace`` backed by one AIO Sandbox container with a published API.

    Subclasses :class:`DockerWorkspace` and overrides only the launch seams
    (``_run_args`` / ``_run_env`` / ``_after_run`` / ``spawn``) plus
    ``session_id``; the ``docker exec`` transport, bind-mounted drive, env
    allowlist and ``down()`` are inherited unchanged.
    """

    def __init__(
        self,
        *,
        image: str = DEFAULT_IMAGE,
        drive_root: str,
        browser: bool = False,
        ready_timeout_s: float = 120.0,
        **docker_kw: Any,
    ) -> None:
        if not _valid_ready_timeout(ready_timeout_s):
            raise ValueError(
                f"ready_timeout_s must be a finite number greater than zero; "
                f"got {ready_timeout_s!r}"
            )
        self._browser = bool(browser)
        self._ready_timeout_s = ready_timeout_s
        self._api_key = secrets.token_urlsafe(32)
        self._api_url: str | None = None
        docker_kw.setdefault("name", f"mo-aio-{uuid.uuid4().hex[:12]}")
        super().__init__(image=image, drive_root=drive_root, **docker_kw)

    def up(self) -> None:
        """Ensure the AIO image is present, then launch via the docker transport.

        The first pull of the AIO image is large enough to outlast ``docker
        run``'s 180 s timeout, so an absent image is pulled up front with the
        ``_PULL_TIMEOUT_S`` budget; a failed or timed-out pull raises naming
        the image and the pull's stderr (never the API key). ``super().up()``
        keeps ``docker run`` and the readiness wait unchanged.
        """
        if self._cid is not None:
            return
        # Daemon first: a down daemon is a clear "not reachable" error, not a
        # misleading "pull failed", and its 20 s-bounded `docker info` bounds
        # the wait for a wedged daemon before the image check even runs.
        self._require_daemon()
        inspect = self._docker("inspect", self._image, timeout=30)
        if inspect.returncode != 0:
            try:
                pull = self._docker("pull", self._image, timeout=_PULL_TIMEOUT_S)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"docker pull timed out after {_PULL_TIMEOUT_S}s for image "
                    f"{self._image!r}"
                ) from exc
            if pull.returncode != 0:
                raise RuntimeError(
                    f"docker pull failed ({pull.returncode}) for image "
                    f"{self._image!r}: {pull.stderr.strip() or pull.stdout.strip()}"
                )
        super().up()

    # --- launch shape -----------------------------------------------------
    def _run_args(self) -> list[str]:
        args = [
            "run",
            "-d",
            "--name",
            self._name,
            "--label",
            "mo.sandbox=1",
            "--label",
            "mo.backend=aio",
            "-v",
            f"{self._drive_root}:{self._mount_path}",
            "-w",
            self._mount_path,
            "-p",
            f"{_AIO_LOOPBACK}::{_API_PORT}",
            "-e",
            "SANDBOX_API_KEY",  # bare name — the value rides env=, never argv
        ]
        if self._cpu:
            args += ["--cpus", str(self._cpu)]
        if self._memory:
            args += ["--memory", str(self._memory)]
        for key in self._env_passthrough:
            # Inherited bare `-e KEY` passthrough (value from our own env).
            if os.environ.get(key) is not None:
                args += ["-e", key]
        if self._browser:
            # Chromium needs an unconfined seccomp profile; the ONLY path to it.
            args += ["--security-opt", "seccomp=unconfined"]
            # Docker's 64 MB default /dev/shm crashes Chromium renderers.
            args += ["--shm-size=2g"]
        else:
            args += ["-e", "DISABLE_BROWSER=true", "-e", "DISABLE_VNC=true"]
        args += ["-e", "DISABLE_JUPYTER=true", "-e", "DISABLE_CODE_SERVER=true"]
        # The image's OWN entrypoint (supervisord) runs — NO command follows.
        args.append(self._image)
        return args

    def _run_env(self) -> dict[str, str] | None:
        return {"SANDBOX_API_KEY": self._api_key}

    def _after_run(self) -> None:
        cid = self._cid
        assert cid is not None  # up() sets _cid before calling us
        port_line = self._published_loopback_port(cid)
        if port_line is None:
            self._fail_ready(cid)  # raises, never returns
        self._api_url = f"http://{port_line}"
        self._await_ready(cid)

    def _published_loopback_port(self, cid: str) -> str | None:
        """The first ``127.0.0.1:<port>`` line of ``docker port <cid> 8080/tcp``."""
        r = self._docker("port", cid, f"{_API_PORT}/tcp", timeout=30)
        if r.returncode != 0:
            return None
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.startswith(f"{_AIO_LOOPBACK}:"):
                return line
        return None

    def _await_ready(self, cid: str) -> None:
        """Poll ``GET <api>/v1/sandbox`` until 200 or ``ready_timeout_s``."""
        url = f"{self._api_url}/v1/sandbox"
        headers = self.api_headers()
        deadline = time.monotonic() + self._ready_timeout_s
        while True:
            if _http_status(url, headers, timeout=5.0) == 200:
                return
            if time.monotonic() >= deadline:
                self._fail_ready(cid)
            time.sleep(0.1)

    def _fail_ready(self, cid: str) -> NoReturn:
        """Capture the log tail, tear down, and raise naming image+timeout+logs."""
        logs = self._docker("logs", "--tail", "40", cid, timeout=30)
        tail = (logs.stdout or logs.stderr or "").strip()
        self.down()
        raise RuntimeError(
            f"aio sandbox {self._image!r} did not become ready within "
            f"{self._ready_timeout_s}s; docker logs: {tail}"
        )

    # --- host-side accessors ----------------------------------------------
    def api_url(self) -> str:
        """The ephemeral loopback URL the AIO API is published on (after ``up()``)."""
        if self._api_url is None:
            raise RuntimeError("AioWorkspace.api_url() called before up()")
        return self._api_url

    def api_headers(self) -> dict[str, str]:
        """The auth header host-side callers send to the AIO API."""
        return {"X-AIO-API-Key": self._api_key}

    def session_id(self) -> str:
        """The container id once up, else the container name (both reapable)."""
        return self._cid or self._name

    # --- scope=agent spawn -------------------------------------------------
    def spawn(
        self,
        argv: Sequence[str],
        *,
        stdin: str,
        timeout: float,
        env: Mapping[str, str],
        cwd: str | None,
    ) -> tuple[int, str, str]:
        """Add the in-box AIO coordinates, then delegate to the docker transport.

        Inside the box the API is on its own loopback (``127.0.0.1:8080``), not
        the host's published port. Both ``MO_AIO_*`` keys cross the shared
        ``_container_env`` allowlist (``MO_`` prefix / ``*_API_KEY`` suffix).
        """
        child = dict(env)
        child.setdefault("MO_AIO_URL", f"http://{_AIO_LOOPBACK}:{_API_PORT}")
        child.setdefault("MO_AIO_API_KEY", self._api_key)
        return super().spawn(
            argv, stdin=stdin, timeout=timeout, env=child, cwd=cwd
        )


def _factory(**kwargs: Any) -> AioWorkspace:
    """Build an :class:`AioWorkspace`, filling image/drive/limits from env.

    ``image`` = kwarg → ``MO_SANDBOX_IMAGE`` → :data:`DEFAULT_IMAGE`; ``drive_root``
    is required (kwarg or ``MO_SHARED_DRIVE_ROOT``); ``browser`` and
    ``ready_timeout_s`` are parsed fail-closed from ``MO_AIO_BROWSER`` /
    ``MO_AIO_READY_TIMEOUT``. ``env`` is the same optional scoped mapping the
    ``docker`` factory honors (default ``os.environ``).
    """
    scoped_env = kwargs.pop("env", None)
    src = scoped_env if scoped_env is not None else os.environ
    image = (
        kwargs.pop("image", None)
        or src.get("MO_SANDBOX_IMAGE")
        or DEFAULT_IMAGE
    )
    drive_root = kwargs.pop("drive_root", None) or src.get("MO_SHARED_DRIVE_ROOT")
    if not drive_root:
        raise RuntimeError(
            "aio workspace requires a drive_root: pass drive_root= or set "
            "MO_SHARED_DRIVE_ROOT"
        )
    kwargs.setdefault("cpu", src.get("MO_SANDBOX_CPU"))
    kwargs.setdefault("memory", src.get("MO_SANDBOX_MEMORY"))
    kwargs.setdefault("browser", _bool_env("MO_AIO_BROWSER", src))
    ready = _float_env("MO_AIO_READY_TIMEOUT", src)
    if ready is not None:
        kwargs.setdefault("ready_timeout_s", ready)
    return AioWorkspace(image=image, drive_root=drive_root, **kwargs)


def register() -> None:
    """Register the ``aio`` backend (idempotent, last-write-wins)."""
    register_workspace_backend("aio", _factory)


# Import-time effect: register the factory. This is the ONLY thing importing
# this module does — no daemon call, no I/O — matching the ``docker`` backend.
register()
