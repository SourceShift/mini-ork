"""Tenki (Luxor) node provider: one Tenki Ubuntu microVM per run (or per node).

``provider: tenki`` in an environment profile makes ``--placement remote`` create
a Tenki sandbox for the run, boot the node-agent inside it and reach it through
the generated ``https://…sb.tenki.sh`` host for the exposed port. The boot
sequence is shared by every sandbox cloud
(:mod:`mini_ork.remote.providers.sandbox_node`); this module is only the Tenki
adapter.

Tenki specifics:

* the exposed port URL is public with no platform auth, so the node-agent binds
  ``0.0.0.0`` and runs with ``--edge-tls`` (TLS is terminated at Tenki's edge);
  the node-agent's own bearer token is the lock.
* idempotency key: ``mo.run`` (and ``mo.node``) as tags AND metadata — names are
  not documented unique, so a tag match is confirmed against the exact-case
  ``mo.run`` in metadata.
* at ``max_duration`` the sandbox is *paused, not terminated* (it still bills
  storage), so ``alive()`` is false for a paused sandbox but the TTL sweep still
  lists and deletes it.
* ``LUXOR_API_KEY`` / ``LUXOR_AUTH_TOKEN`` take precedence over the legacy
  ``TENKI_API_KEY`` / ``TENKI_AUTH_TOKEN``.
* the connection is environment-only: base URL from ``LUXOR_BASE_URL`` (else
  ``TENKI_BASE_URL``) and workspace from ``LUXOR_WORKSPACE_ID`` (else
  ``TENKI_WORKSPACE_ID``), because ``create``, ``attach``, ``release`` and
  ``reap`` run in separate processes that only see the environment.
* exec returns ``timed_out`` as a flag (output kept), and background processes
  hang unless stdin/stdout/stderr are all redirected.

Ported from deer-flow's ``community/tenki/`` (MIT, commit
``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``); see ``THIRD_PARTY.md``.
Credentials are read through the vault chain and fail closed.
"""
from __future__ import annotations

import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mini_ork.remote.providers.base import (
    ProviderUnavailableError,
    register_node_provider,
    resolve_provider_secret,
)
from mini_ork.remote.providers.sandbox_node import (
    BootOptions,
    SandboxNodeProvider,
    memory_gib,
    node_label,
    run_labels,
    sandbox_name,
    ttl_minutes_default,
)

__all__ = ["TenkiOptions", "TenkiProvider", "NAME"]

NAME = "tenki"
_DEFAULT_DISK_GB = 20
_CREDENTIALS = (
    ("LUXOR_API_KEY", "api_key"),
    ("LUXOR_AUTH_TOKEN", "auth_token"),
    ("TENKI_API_KEY", "api_key"),
    ("TENKI_AUTH_TOKEN", "auth_token"),
)

# The connection knobs that used to be accepted inline as ``provider_options``.
# They are environment-only now; naming one fails closed naming the env vars.
_REMOVED_INLINE_OPTIONS = {
    "workspace_id": ("LUXOR_WORKSPACE_ID", "TENKI_WORKSPACE_ID"),
    "base_url": ("LUXOR_BASE_URL", "TENKI_BASE_URL"),
}


@dataclass(frozen=True)
class TenkiOptions:
    """``provider_options`` keys (all optional): ``image``, ``max_duration_s``,
    ``disk_gb``, ``python``, ``bootstrap``, ``ready_timeout_s``.

    The connection is environment-only (base URL from ``LUXOR_BASE_URL`` else
    ``TENKI_BASE_URL``; workspace from ``LUXOR_WORKSPACE_ID`` else
    ``TENKI_WORKSPACE_ID``) — see :func:`_client` — because ``create``,
    ``attach``, ``release`` and ``reap`` run in separate processes that only
    see the environment. Naming a connection knob in ``provider_options``
    fails closed naming the environment variables to set instead."""

    image: str = ""
    max_duration_s: int = 0
    disk_gb: int = _DEFAULT_DISK_GB
    cpu_cores: int | None = None
    memory_mb: int | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    allow_domains: list[str] = field(default_factory=list)
    boot: BootOptions = field(default_factory=BootOptions)

    _KNOWN = frozenset({"image", "max_duration_s", "disk_gb", "python",
                        "bootstrap", "ready_timeout_s"})

    @classmethod
    def resolve(cls, profile: Any, env: Mapping[str, str]) -> "TenkiOptions":
        opts = dict(getattr(profile, "provider_options", None) or {})
        removed = sorted(set(opts) & set(_REMOVED_INLINE_OPTIONS))
        if removed:
            raise ProviderUnavailableError(
                "tenki: " + "; ".join(
                    f"provider_options.{key!r} is not supported — set "
                    f"{' or '.join(_REMOVED_INLINE_OPTIONS[key])} in the "
                    f"environment instead"
                    for key in removed))
        unknown = sorted(set(opts) - cls._KNOWN)
        if unknown:
            raise ProviderUnavailableError(
                f"tenki: unknown provider_options {unknown}; known: {sorted(cls._KNOWN)}")
        resources = dict(getattr(profile, "resources", None) or {})
        cpus = resources.get("cpus")
        cpu_cores = int(cpus) if cpus not in (None, "") else None
        memory_raw = resources.get("memory")
        if memory_raw in (None, ""):
            memory_mb = None
        else:
            memory_mb = memory_gib(memory_raw, provider=NAME) * 1024
            if memory_mb % 2:
                raise ProviderUnavailableError(
                    f"tenki: resources.memory must resolve to an even number of MiB "
                    f"(got {memory_mb} MiB)")
        disk_gb = int(opts.get("disk_gb") or _DEFAULT_DISK_GB)
        if resources.get("disk") not in (None, ""):
            disk_gb = memory_gib(resources.get("disk"), provider=NAME)
        network = str(getattr(profile, "network", "") or "full")
        allow_domains = [str(d) for d in (getattr(profile, "allow_domains", None) or [])]
        if network == "allowlist" and not allow_domains:
            raise ProviderUnavailableError(
                "tenki: network: allowlist needs allow_domains (an empty list would "
                "block the LLM APIs and pip)")
        return cls(
            image=str(opts.get("image") or getattr(profile, "image", "") or ""),
            max_duration_s=int(opts.get("max_duration_s") or ttl_minutes_default(env) * 60),
            disk_gb=disk_gb,
            cpu_cores=cpu_cores,
            memory_mb=memory_mb,
            env={str(k): str(v) for k, v in (getattr(profile, "env", None) or {}).items()},
            allow_domains=allow_domains if network == "allowlist" else [],
            boot=BootOptions.from_profile(profile, opts),
        )


# --- SDK seams ------------------------------------------------------------------


def _sdk() -> Any:
    try:
        import tenki_sandbox  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ProviderUnavailableError(
            "tenki: the Tenki (Luxor) SDK is not installed — pip install 'mini-ork[tenki]'"
        ) from exc
    return tenki_sandbox


def _credential(env: Mapping[str, str]) -> tuple[str, str]:
    """The first present credential and which client kwarg it feeds."""
    for key, param in _CREDENTIALS:
        try:
            return param, resolve_provider_secret(key, env, provider=NAME)
        except ProviderUnavailableError:
            continue
    raise ProviderUnavailableError(
        "tenki: needs one of LUXOR_API_KEY, LUXOR_AUTH_TOKEN, TENKI_API_KEY, "
        "TENKI_AUTH_TOKEN: set it in the environment, in "
        "$MINI_ORK_HOME/config/secrets.local.sh, or in a backend declared in "
        "config/vault.yaml (check with: mini-ork vault which TENKI_API_KEY)")


def _base_url(env: Mapping[str, str]) -> str:
    """The env-only API endpoint: ``LUXOR_BASE_URL``, else ``TENKI_BASE_URL``."""
    return str(env.get("LUXOR_BASE_URL") or env.get("TENKI_BASE_URL") or "").strip()


def _workspace(env: Mapping[str, str]) -> str:
    """The env-only workspace: ``LUXOR_WORKSPACE_ID``, else ``TENKI_WORKSPACE_ID``."""
    return str(env.get("LUXOR_WORKSPACE_ID")
               or env.get("TENKI_WORKSPACE_ID") or "").strip()


def _client(env: Mapping[str, str]) -> Any:
    param, value = _credential(env)
    # The base URL must reach every verb: get_sandbox / find_run_sandbox /
    # list_sandboxes build their own client from the environment alone, so
    # ``LUXOR_BASE_URL`` / ``TENKI_BASE_URL`` are the only place the endpoint can
    # live. Without it, release() would 404 the sandbox as gone and reap()
    # would never list it while it keeps billing.
    base_url = _base_url(env)
    kwargs: dict[str, Any] = {"base_url": base_url or None}
    kwargs[param] = value
    return _sdk().Client(**kwargs)


def _is(exc: BaseException, *names: str) -> bool:
    return any(cls.__name__ in names for cls in type(exc).__mro__)


def _unavailable(action: str, exc: BaseException) -> ProviderUnavailableError:
    return ProviderUnavailableError(f"tenki: {action} failed: {type(exc).__name__}: {exc}")


def _tags(run_id: str, node_id: str = "") -> list[str]:
    """Tenki tags are lower-cased by the SDK; metadata stays exact-case."""
    tags = ["mo.sandbox", "mo.provider:tenki", f"mo.run:{run_id.lower()[:63]}"]
    if node_id:
        tags.append(f"mo.node:{node_label(node_id).lower()}")
    return tags


def _as_text(data: Any) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return "" if data is None else str(data)


# --- the adapter ------------------------------------------------------------------


class _TenkiSandbox:
    """A Tenki sandbox as :class:`~.sandbox_node.SandboxHandle`."""

    def __init__(self, sandbox: Any) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.id)
        self.name = str(getattr(sandbox, "name", "") or sandbox.id)
        self._home = ""

    @property
    def labels(self) -> dict[str, str]:
        try:
            return dict(self._sandbox.info().metadata)
        except Exception:  # noqa: BLE001
            return {}

    def alive(self) -> bool:
        try:
            return "RUNNING" in str(self._sandbox.info().state).upper()
        except Exception:  # noqa: BLE001
            return False

    def home(self) -> str:
        if not self._home:
            rc, out = self.run("printf %s \"$HOME\"", timeout=30)
            if rc != 0 or not out.strip():
                raise ProviderUnavailableError(f"tenki: cannot read $HOME in {self.id}: {out}")
            self._home = out.strip()
        return self._home

    def upload(self, data: bytes, path: str) -> None:
        try:
            self._sandbox.fs.write_bytes(path, data)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable(f"upload {path}", exc) from exc

    def download(self, path: str) -> bytes:
        # Deliberately raw: the SandboxHandle contract treats any exception here
        # as "the sandbox is not there", so it must not be wrapped.
        return bytes(self._sandbox.fs.read_bytes(path))

    def run(self, command: str, *, timeout: int) -> tuple[int, str]:
        try:
            result = self._sandbox.exec("bash", "-lc", command, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("exec", exc) from exc
        rc = 124 if getattr(result, "timed_out", False) else int(result.exit_code)
        return rc, f"{_as_text(result.stdout)}{_as_text(result.stderr)}"

    def start_background(self, command: str) -> None:
        # An exec of a background process hangs unless all three streams are
        # redirected away from the exec's pipes.
        script = f"setsid nohup bash -lc {shlex.quote(command)} </dev/null >/dev/null 2>&1 &"
        try:
            self._sandbox.exec("bash", "-lc", script, timeout=60)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("node-agent start", exc) from exc

    def endpoint(self, port: int) -> tuple[str, dict[str, str]]:
        try:
            return str(self._sandbox.expose_port(port).url), {}
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("expose port", exc) from exc

    def delete(self, *, wait: bool) -> None:
        del wait  # close is idempotent on one handle
        try:
            self._sandbox.close()
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "SessionNotFoundError", "SessionTerminatedError"):
                return
            raise _unavailable("sandbox close", exc) from exc


class TenkiProvider(SandboxNodeProvider):
    name = NAME
    kind = "Tenki (Luxor) Ubuntu microVM per run"
    sdk_module = "tenki_sandbox"
    credential_keys = ("TENKI_API_KEY",)
    node_bind = "0.0.0.0"

    def boot_options(self, profile: Any, env: Mapping[str, str]) -> BootOptions:
        return TenkiOptions.resolve(profile, env).boot

    def spawn_sandbox(self, *, run_id: str, profile: Any,
                      env: Mapping[str, str], node_id: str = "") -> _TenkiSandbox:
        opts = TenkiOptions.resolve(profile, env)
        client = _client(env)
        workspace = _workspace(env)
        kwargs: dict[str, Any] = {
            "wait": False,
            "name": sandbox_name(run_id, node_id),
            "allow_inbound": True,
            "allow_outbound": True,
            "metadata": run_labels(NAME, run_id, node_id),
            "tags": _tags(run_id, node_id),
            "env": dict(opts.env),
            "disk_size_gb": opts.disk_gb,
            "max_duration": opts.max_duration_s,
        }
        if opts.image:
            kwargs["image"] = opts.image
        if workspace:
            kwargs["workspace_id"] = workspace
        if opts.cpu_cores is not None:
            kwargs["cpu_cores"] = opts.cpu_cores
        if opts.memory_mb is not None:
            kwargs["memory_mb"] = opts.memory_mb
        if opts.allow_domains:
            kwargs["allow_domains"] = opts.allow_domains
        try:
            sandbox = client.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("sandbox create", exc) from exc
        try:
            sandbox.wait_ready(timeout=opts.boot.ready_timeout_s)
        except Exception as exc:  # noqa: BLE001
            # deer-flow's pattern: keep the handle on a readiness failure so it
            # can still be terminated.
            try:
                sandbox.close()
            except Exception:  # noqa: BLE001  # fallback-guard: allow: best-effort cleanup before re-raising the boot error; the server-side TTL and the sweep are the net
                pass
            raise _unavailable("sandbox wait_ready", exc) from exc
        return _TenkiSandbox(sandbox)

    def find_run_sandbox(self, *, run_id: str, env: Mapping[str, str],
                         node_id: str = "") -> _TenkiSandbox | None:
        client = _client(env)
        workspace = _workspace(env)
        list_kwargs: dict[str, Any] = {"tags": _tags(run_id, node_id)}
        if workspace:
            list_kwargs["workspace_id"] = workspace
        try:
            sandboxes = client.list(**list_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("sandbox list", exc) from exc
        for sandbox in sandboxes:
            info = sandbox.info()
            # ``run_labels`` stores ``mo.run`` as ``run_id[:63]`` (and the tag
            # query above truncates the same way), so a run id longer than the
            # platform cap is re-found by its truncated key, not the full id.
            if (info.metadata or {}).get("mo.run") != run_id[:63]:
                continue
            if node_id and (info.metadata or {}).get("mo.node") != node_label(node_id):
                continue
            return _TenkiSandbox(sandbox)
        return None

    def get_sandbox(self, handle: str, env: Mapping[str, str]) -> _TenkiSandbox | None:
        client = _client(env)
        try:
            sandbox = client.get(handle)
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "SessionNotFoundError", "SessionTerminatedError"):
                return None
            raise _unavailable(f"sandbox get {handle}", exc) from exc
        return _TenkiSandbox(sandbox)

    def list_sandboxes(self, env: Mapping[str, str]) -> Iterable[_TenkiSandbox]:
        client = _client(env)
        workspace = _workspace(env)
        # Paused sandboxes are included: at max_duration Tenki pauses (not
        # terminates), and a paused sandbox still bills storage and must be swept.
        list_kwargs: dict[str, Any] = {"tags": ["mo.sandbox", "mo.provider:tenki"]}
        if workspace:
            list_kwargs["workspace_id"] = workspace
        return [_TenkiSandbox(sb) for sb in client.list(**list_kwargs)]

    def _reap_preflight(self, env: Mapping[str, str]) -> bool:
        # The four-key chain means the generic ``credential_keys`` preflight
        # (TENKI_API_KEY only) would wrongly fail a LUXOR-keyed host. Resolve
        # the actual credential instead and leave ``env`` untouched, so the
        # sweep's ``list_sandboxes`` -> ``_credential`` re-selects the SAME key
        # and client kwarg — never a value injected under TENKI_API_KEY that
        # would shadow a real TENKI_AUTH_TOKEN and be misread as ``api_key``.
        try:
            _credential(env)
        except ProviderUnavailableError:
            return False  # fail-open: no credential → sweep nothing
        return True


register_node_provider(NAME, TenkiProvider)
