"""OpenSandbox node provider: one self-hosted sandbox per run (or per node).

``provider: opensandbox`` in an environment profile makes ``--placement remote``
create an OpenSandbox sandbox (a container on the operator's own Docker or
Kubernetes server), boot the node-agent inside it on ``127.0.0.1:7091`` and
reach it through OpenSandbox's execd proxy. The boot sequence is shared by every
sandbox cloud (:mod:`mini_ork.remote.providers.sandbox_node`); this module is
only the OpenSandbox adapter.

OpenSandbox specifics:

* it is the only cloud provider with a fully local tier: ``opensandbox-server``
  on the operator's own Docker, no account and (for a loopback server) no API
  key. The reaper preflight keys on ``OPEN_SANDBOX_DOMAIN`` so a host that never
  configured a server never imports the SDK.
* the execd proxy forwards to ``127.0.0.1:<port>`` and checks the per-sandbox
  access token (``X-EXECD-ACCESS-TOKEN``) in ``get_endpoint().headers`` before
  proxying, so every request must carry them; the node-agent stays on loopback.
* the server generates the sandbox id — there is no name, so metadata is the
  idempotency key (``mo.run`` / ``mo.node``), exactly like E2B.
* exec returns a non-zero exit (does not raise); a timeout is ``exit_code is
  None`` with ``error.name == "CommandExecError"``. Docker host network mode
  would hand every sandbox the host's port 7091, so an endpoint with no proxy
  path is refused; mini-ork needs ``network_mode = "bridge"`` (or Kubernetes).

Ported from deer-flow's ``community/opensandbox/`` (MIT, commit
``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``); see ``THIRD_PARTY.md``.
``OPEN_SANDBOX_DOMAIN`` and ``OPEN_SANDBOX_API_KEY`` resolve through the vault
chain, while ``OPEN_SANDBOX_PROTOCOL`` and
``OPEN_SANDBOX_ALLOW_INSECURE_REMOTE`` are plain environment variables. The
connection is environment-only — there are no inline ``provider_options`` for
it — because ``create``, ``attach``, ``release`` and ``reap`` run in separate
processes that only see the environment, so a provider_option alone would
silently apply to ``create`` and leave the other verbs reaching the wrong
server. Both tiers fail closed; the API key is optional (a local
``OPENSANDBOX_INSECURE_SERVER=YES`` server needs none).
"""
from __future__ import annotations

import ipaddress
import os
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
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

__all__ = ["OpenSandboxOptions", "OpenSandboxProvider", "NAME"]

NAME = "opensandbox"
_DEFAULT_IMAGE = "python:3.11-bookworm"
_READY_TIMEOUT_S = 120
_DEAD_STATES = ("terminated", "failed", "deleted", "stopped")


# The connection knobs that used to be accepted inline as ``provider_options``.
# They are environment-only now; naming one fails closed pointing at the env var.
_REMOVED_INLINE_OPTIONS = {
    "domain": "OPEN_SANDBOX_DOMAIN",
    "protocol": "OPEN_SANDBOX_PROTOCOL",
    "allow_insecure_remote": "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE",
}


@dataclass(frozen=True)
class OpenSandboxOptions:
    """``provider_options`` keys (all optional): ``image``, ``ttl_s``,
    ``ready_timeout_s``, ``python`` and ``bootstrap``.

    The connection is environment-only (``OPEN_SANDBOX_DOMAIN``,
    ``OPEN_SANDBOX_PROTOCOL``, ``OPEN_SANDBOX_ALLOW_INSECURE_REMOTE``), because
    ``create``, ``attach``, ``release`` and ``reap`` run in separate processes
    that only see the environment — an inline value would otherwise silently
    apply to ``create`` alone and leave the reattach/teardown paths reaching the
    wrong server, or worse, a non-loopback server over cleartext. Naming a
    connection knob in ``provider_options`` fails closed naming the environment
    variable to set instead. See :func:`_connection`."""

    image: str = ""
    ttl_s: int = 0
    env: Mapping[str, str] = field(default_factory=dict)
    resource: Mapping[str, str] = field(default_factory=dict)
    boot: BootOptions = field(default_factory=BootOptions)

    _KNOWN = frozenset({"image", "ttl_s", "ready_timeout_s", "python", "bootstrap"})

    @classmethod
    def resolve(cls, profile: Any, env: Mapping[str, str]) -> "OpenSandboxOptions":
        opts = dict(getattr(profile, "provider_options", None) or {})
        removed = sorted(set(opts) & set(_REMOVED_INLINE_OPTIONS))
        if removed:
            raise ProviderUnavailableError(
                "opensandbox: " + "; ".join(
                    f"provider_options.{key!r} is not supported — set "
                    f"{_REMOVED_INLINE_OPTIONS[key]} in the environment instead"
                    for key in removed))
        unknown = sorted(set(opts) - cls._KNOWN)
        if unknown:
            raise ProviderUnavailableError(
                f"opensandbox: unknown provider_options {unknown}; known: "
                f"{sorted(cls._KNOWN)}")
        if str(getattr(profile, "network", "") or "full") == "allowlist":
            # Egress needs the server's bridge mode plus an egress sidecar,
            # which this adapter does not wire up yet.
            raise ProviderUnavailableError(
                "opensandbox: network: allowlist is not wired for opensandbox yet; "
                "use network: full")
        resources = dict(getattr(profile, "resources", None) or {})
        resource: dict[str, str] = {}
        cpus = resources.get("cpus")
        if cpus not in (None, ""):
            resource["cpu"] = str(cpus)
        memory = memory_gib(resources.get("memory"), provider=NAME)
        if memory is not None:
            resource["memory"] = f"{memory}Gi"
        return cls(
            image=str(opts.get("image") or getattr(profile, "image", "") or _DEFAULT_IMAGE),
            ttl_s=int(opts.get("ttl_s") or ttl_minutes_default(env) * 60),
            env={str(k): str(v) for k, v in (getattr(profile, "env", None) or {}).items()},
            resource=resource,
            boot=BootOptions.from_profile(profile, opts),
        )


def _host(domain: str) -> str:
    """The host part of a ``host[:port]`` (or ``scheme://host[:port]``) domain."""
    text = str(domain or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):  # [::1]:8080
        end = text.find("]")
        return text[1:end] if end != -1 else text
    if text.count(":") == 1:  # host:port (a bare IPv6 keeps both colons)
        text = text.split(":", 1)[0]
    return text


def _is_loopback_host(host: str) -> bool:
    """True for ``localhost``, ``127.0.0.0/8`` and ``::1``."""
    host = str(host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# --- SDK seams ------------------------------------------------------------------


def _sdk() -> Any:
    os.environ.setdefault("OPENSANDBOX_DISABLE_METRICS", "1")
    try:
        from opensandbox.config.connection_sync import ConnectionConfigSync
        from opensandbox.models.execd import RunCommandOpts
        from opensandbox.models.sandboxes import SandboxFilter
        from opensandbox.sync.manager import SandboxManagerSync
        from opensandbox.sync.sandbox import SandboxSync
    except ImportError as exc:
        raise ProviderUnavailableError(
            "opensandbox: the OpenSandbox SDK is not installed — "
            "pip install 'mini-ork[opensandbox]'") from exc
    return SimpleNamespace(
        ConnectionConfigSync=ConnectionConfigSync,
        RunCommandOpts=RunCommandOpts,
        SandboxFilter=SandboxFilter,
        SandboxManagerSync=SandboxManagerSync,
        SandboxSync=SandboxSync,
    )


def _optional_api_key(env: Mapping[str, str]) -> str | None:
    """The API key is optional: a local insecure server needs none.

    Only the "not configured anywhere" signal returns ``None``; a broken vault
    backend must fail closed, not silently connect without the key."""
    try:
        return resolve_provider_secret("OPEN_SANDBOX_API_KEY", env, provider=NAME)
    except ProviderSecretMissing:
        return None


def _protocol_from(env: Mapping[str, str]) -> str:
    protocol = str(env.get("OPEN_SANDBOX_PROTOCOL") or "http").strip()
    if protocol not in ("http", "https"):
        raise ProviderUnavailableError(
            f"opensandbox: OPEN_SANDBOX_PROTOCOL must be http or https (got {protocol!r})")
    return protocol


def _allow_insecure_remote(env: Mapping[str, str]) -> bool:
    raw = str(env.get("OPEN_SANDBOX_ALLOW_INSECURE_REMOTE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _guard_cleartext(protocol: str, domain: str, allow_insecure: bool) -> None:
    if protocol == "http" and not allow_insecure and not _is_loopback_host(_host(domain)):
        raise ProviderUnavailableError(
            "opensandbox: the node-agent bearer token would cross the network in "
            "cleartext; use https or a loopback server (or set "
            "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE=true to disable this check — unsafe)")


def _connection(env: Mapping[str, str]) -> Any:
    """The connection config for every verb (create, list, connect, kill).

    The connection is environment-only: ``create``, ``attach``, ``release`` and
    ``reap`` run in separate processes that only see ``env``, so the domain,
    protocol and insecure-remote allowance are resolved here from the environment
    alone (through the vault chain). The cleartext guard runs before the first
    SDK import, so every verb fails closed exactly alike."""
    os.environ.setdefault("OPENSANDBOX_DISABLE_METRICS", "1")
    domain = resolve_provider_secret("OPEN_SANDBOX_DOMAIN", env, provider=NAME)
    protocol = _protocol_from(env)
    allow_insecure = _allow_insecure_remote(env)
    _guard_cleartext(protocol, domain, allow_insecure)
    return _sdk().ConnectionConfigSync(
        domain=domain,
        api_key=_optional_api_key(env),
        protocol=protocol,
    )


def _is(exc: BaseException, *names: str) -> bool:
    return any(cls.__name__ in names for cls in type(exc).__mro__)


def _is_gone(exc: BaseException) -> bool:
    """A missing sandbox: the SDK's not-found class, or an HTTP error carrying
    status code 404. A bare ``"404"`` substring is deliberately not matched — a
    connection error naming port 4040 (or any id containing ``404``) is not a
    missing sandbox."""
    if _is(exc, "NotFoundException", "SandboxNotFoundException"):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    return status is not None and str(status) == "404"


def _unavailable(action: str, exc: BaseException) -> ProviderUnavailableError:
    return ProviderUnavailableError(
        f"opensandbox: {action} failed: {type(exc).__name__}: {exc}")


def _as_texts(messages: Any) -> str:
    return "".join(str(getattr(m, "text", "") or "") for m in (messages or []))


# --- the adapter ------------------------------------------------------------------


class _OpenSandbox:
    """An OpenSandbox sandbox as :class:`~.sandbox_node.SandboxHandle`."""

    def __init__(self, sandbox: Any, protocol: str = "http",
                 allow_insecure_remote: bool = False) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.id)
        self.name = self.id
        self._protocol = protocol
        self._allow_insecure = allow_insecure_remote
        self._home = ""

    @property
    def labels(self) -> dict[str, str]:
        try:
            return dict(self._sandbox.get_info().metadata or {})
        except Exception:  # noqa: BLE001
            return {}

    def alive(self) -> bool:
        try:
            return str(self._sandbox.get_info().status.state).lower() == "running"
        except Exception:  # noqa: BLE001
            return False

    def home(self) -> str:
        if not self._home:
            rc, out = self.run("printf %s \"$HOME\"", timeout=30)
            if rc != 0 or not out.strip():
                raise ProviderUnavailableError(
                    f"opensandbox: cannot read $HOME in {self.id}: {out}")
            self._home = out.strip()
        return self._home

    def upload(self, data: bytes, path: str) -> None:
        try:
            self._sandbox.files.write_file(path, data, mode=0o600)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable(f"upload {path}", exc) from exc

    def download(self, path: str) -> bytes:
        return bytes(self._sandbox.files.read_bytes(path))

    def run(self, command: str, *, timeout: int) -> tuple[int, str]:
        try:
            result = self._sandbox.commands.run(
                f"bash -lc {shlex.quote(command)}",
                opts=_sdk().RunCommandOpts(timeout=timedelta(seconds=timeout)),
            )
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("exec", exc) from exc
        output = f"{_as_texts(result.logs.stdout)}{_as_texts(result.logs.stderr)}"
        exit_code = result.exit_code
        if exit_code is not None:
            return int(exit_code), output
        error = getattr(result, "error", None)
        name = str(getattr(error, "name", "") or "")
        value = str(getattr(error, "value", "") or "")
        if name == "CommandExecError" and value == "context deadline exceeded":
            return 124, output
        detail = f" {name}: {value}" if (name or value) else ""
        return 1, output + detail

    def start_background(self, command: str) -> None:
        try:
            self._sandbox.commands.run(
                f"bash -lc {shlex.quote(command)}",
                opts=_sdk().RunCommandOpts(background=True),
            )
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("node-agent start", exc) from exc

    def endpoint(self, port: int) -> tuple[str, dict[str, str]]:
        ep = self._sandbox.get_endpoint(port)
        text = str(ep.endpoint)
        headers = dict(ep.headers or {})
        if text.endswith(f":{port}") and "/" not in text:
            raise ProviderUnavailableError(
                f"opensandbox: sandbox {self.id} endpoint {text!r} has no proxy path — "
                "the OpenSandbox server runs network_mode=host; mini-ork needs "
                "network_mode=bridge or a Kubernetes runtime")
        if (self._protocol == "http" and not self._allow_insecure
                and not _is_loopback_host(_host(text))):
            raise ProviderUnavailableError(
                "opensandbox: the node-agent bearer token would cross the network in "
                f"cleartext to {_host(text)!r}; use https or a loopback server (or set "
                "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE=true to disable this check — unsafe)")
        return f"{self._protocol}://{text}", headers

    def delete(self, *, wait: bool) -> None:
        del wait  # kill is synchronous
        try:
            self._sandbox.kill()
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "NotFoundException", "SandboxNotFoundException",
                   "ConflictException", "ConflictError"):
                return
            raise _unavailable(f"sandbox kill {self.id}", exc) from exc


class OpenSandboxProvider(SandboxNodeProvider):
    name = NAME
    kind = "OpenSandbox container per run (self-hosted)"
    sdk_module = "opensandbox"
    credential_keys = ("OPEN_SANDBOX_DOMAIN",)

    def boot_options(self, profile: Any, env: Mapping[str, str]) -> BootOptions:
        return OpenSandboxOptions.resolve(profile, env).boot

    def spawn_sandbox(self, *, run_id: str, profile: Any,
                      env: Mapping[str, str], node_id: str = "") -> _OpenSandbox:
        opts = OpenSandboxOptions.resolve(profile, env)
        kwargs: dict[str, Any] = {
            "image": opts.image,
            "timeout": timedelta(seconds=opts.ttl_s),
            "ready_timeout": timedelta(seconds=_READY_TIMEOUT_S),
            "env": dict(opts.env),
            "metadata": run_labels(NAME, run_id, node_id),
            "resource": dict(opts.resource),
            "connection_config": _connection(env),
        }
        try:
            sandbox = _sdk().SandboxSync.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("sandbox create", exc) from exc
        return _OpenSandbox(
            sandbox, protocol=_protocol_from(env),
            allow_insecure_remote=_allow_insecure_remote(env))

    def _list(self, env: Mapping[str, str],
              metadata: dict[str, str]) -> list[Any]:
        sdk = _sdk()
        manager = sdk.SandboxManagerSync.create(_connection(env))
        infos: list[Any] = []
        page = 1
        while True:
            result = manager.list_sandbox_infos(
                sdk.SandboxFilter(metadata=metadata, states=None, page=page,
                                  page_size=100))
            items = list(getattr(result, "sandbox_infos", None) or [])
            infos.extend(items)
            if len(items) < 100:
                return infos
            page += 1

    def find_run_sandbox(self, *, run_id: str, env: Mapping[str, str],
                         node_id: str = "") -> _OpenSandbox | None:
        # No name to key on, so metadata IS the idempotency key (as in E2B). A
        # per-node lookup must add mo.node, or a sibling node's sandbox would be
        # returned and handed this node another node's machine.
        query = {LABEL_PROVIDER: NAME, LABEL_RUN: run_id[:63]}
        if node_id:
            query[LABEL_NODE] = node_label(node_id)
        try:
            infos = self._list(env, query)
        except ProviderUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("sandbox list", exc) from exc
        for info in infos:
            state = str(getattr(getattr(info, "status", None), "state", "")
                        or "").lower()
            if state in _DEAD_STATES:
                continue
            sandbox = self.get_sandbox(str(info.id), env)
            if sandbox is not None:
                return sandbox
        return None

    def get_sandbox(self, handle: str, env: Mapping[str, str]) -> _OpenSandbox | None:
        try:
            sandbox = _sdk().SandboxSync.connect(
                handle, connection_config=_connection(env), skip_health_check=True)
        except ProviderUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _is_gone(exc):
                return None
            raise _unavailable(f"sandbox connect {handle}", exc) from exc
        return _OpenSandbox(sandbox, protocol=_protocol_from(env),
                            allow_insecure_remote=_allow_insecure_remote(env))

    def list_sandboxes(self, env: Mapping[str, str]) -> Iterable[_OpenSandboxListed]:
        query = {LABEL_SANDBOX: "1", LABEL_PROVIDER: NAME}
        return [_OpenSandboxListed(info, env) for info in self._list(env, query)]


class _OpenSandboxListed:
    """A listed sandbox for the TTL sweep: id + labels, deleted by connect+kill."""

    def __init__(self, info: Any, env: Mapping[str, str]) -> None:
        self.id = str(info.id)
        self.name = self.id
        self.labels = dict(getattr(info, "metadata", None) or {})
        self._env = env

    def delete(self, *, wait: bool) -> None:
        sandbox = OpenSandboxProvider().get_sandbox(self.id, self._env)
        if sandbox is not None:
            sandbox.delete(wait=wait)


register_node_provider(NAME, OpenSandboxProvider)
